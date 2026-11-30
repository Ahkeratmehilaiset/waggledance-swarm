"""Rule 15 registration and evidence receipts: what a record must bind, and what it refuses.

Every record here is synthetic: invented identities, providers and digests. Nothing is read from a bridge, a
repository host or a provider. Every refusal has a twin that passes from the same fixture.
"""
from __future__ import annotations

import copy
import hashlib
import json

import pytest

from tools import rule15_receipts as receipts

REPOSITORY = "example-owner/example-repo"
BASE, HEAD, OLD_HEAD, MID_HEAD, SIGNER = "a" * 40, "b" * 40, "c" * 40, "e" * 40, "d" * 40
CREATED = "2026-01-10T10:00:00Z"
LANES = ("lane-lead", "lane-tools", "reviewer-one", "reviewer-two")
MEASURES = {"usefulness_score": "higher", "defects_per_release": "lower"}
HARMS = ["hold_not_honoured", "release_reverted", "private_data_exposed"]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def says(problems: list[str], text: str) -> bool:
    return any(text in problem for problem in problems)


def both(*changes):
    def change(fields):
        for one in changes:
            one(fields)
    return change


# --------------------------------------------------------------------------------------------------
# fixtures: one registration and one receipt that support a release
# --------------------------------------------------------------------------------------------------


def reviewers() -> list[dict]:
    return [
        {"identity": "lane-lead", "provider": "alpha", "role": "build_lead", "standing": "requested"},
        {"identity": "lane-tools", "provider": "alpha", "role": "build_tools", "standing": "requested"},
        {"identity": "reviewer-one", "provider": "beta", "role": "rco", "standing": "requested"},
        {"identity": "reviewer-two", "provider": "beta", "role": "rco", "standing": "requested"},
        {"identity": "reviewer-three", "provider": "beta", "role": "rco", "standing": "alternate"},
        {"identity": "helper-gamma", "provider": "gamma", "role": "helper", "standing": "requested"},
    ]


def runner_seat(provider: str, standing: str = "requested") -> dict:
    return {"identity": "helper-" + provider, "provider": provider, "role": "helper", "standing": standing}


def registration_fields(**changes: object) -> dict:
    fields = {
        "schema": receipts.REGISTRATION_SCHEMA, "repository": REPOSITORY, "pull_request": 41, "base": BASE,
        "head": HEAD, "change_manifest_sha256": sha("manifest"), "changed_paths": 2, "diff_sha256": sha("diff"),
        "diff_bytes": 1234, "classifier_sha256": sha("classifier"),
        "paths": [{"path": "docs/a.md", "scope": "rule15.bridge-list", "class": "b"},
                  {"path": "tools/b.py", "scope": "rule15.bridge-list", "class": "b"}],
        "policy_sha256": sha("policy"), "envelope_sha256": sha("envelope"), "roster_sha256": sha("roster"),
        "amendment_kind": "", "amendment_registration_sha256": "", "author": "lane-author",
        "reviewers": reviewers(), "recusals": [{"identity": "lane-designer", "reason": "design_source"}],
        "supersedes_receipt_sha256": "", "carried_negatives": [], "created_utc": CREATED}
    fields.update(changes)
    if "changed_paths" not in changes and type(fields["paths"]) is list and fields["paths"]:
        fields["changed_paths"] = len(fields["paths"])
    return fields


def registration(**changes: object) -> dict:
    """A sealed registration, valid unless a change makes it invalid."""
    return receipts.sealed(registration_fields(**changes), "registration_sha256")


def tag(provider: str) -> str:
    return "" if provider == "gamma" else " " + provider


def helper_row(provider: str = "gamma") -> dict:
    return {"outcome": "pass", "run": "https://example.invalid/runs/7/attempts/1/" + provider, "signer_commit": SIGNER,
            "row_sha256": sha("row" + tag(provider)), "request_sha256": sha("helper-request" + tag(provider)),
            "response_sha256": sha("response" + tag(provider)), "model": "test-model-1", "diff_sha256": sha("diff"),
            "diff_bytes": 1234}


def helper_result(reg: dict, providers: tuple[str, ...]) -> dict:
    seats = {provider: {"platform": provider.capitalize(), "state": "pass",
                        "reason": "explicit pass at this base and head", "rows": 1, "evidence": [helper_row(provider)]}
             for provider in providers}
    return {"schema": receipts.HELPER_SEAT_SCHEMA, "base": reg["base"], "head": reg["head"],
            "change_manifest_sha256": reg["change_manifest_sha256"], "claimed": True, "enabled": True, "seats": seats,
            "anomalies": [], "blocked": False,
            "counted_platforms": sorted(provider.capitalize() for provider in providers), "ok": True}


def receipt_fields(reg: dict, helpers: tuple[str, ...] = ("gamma",)) -> dict:
    digest, head = reg["registration_sha256"], reg["head"]
    providers = {entry["identity"]: entry["provider"] for entry in reg["reviewers"]}
    requests = [{"identity": lane, "kind": "bridge", "request_id": "review-" + lane,
                 "source_sha256": sha("request " + lane), "registration_sha256": digest, "head": head}
                for lane in LANES]
    responses = [{"identity": lane, "outcome": "pass", "request_id": "review-" + lane,
                  "source_sha256": sha("pass " + lane), "head": head, "reason": "", "retracts": ""} for lane in LANES]
    attribution = [{"identity": lane, "provider": providers[lane], "issuer": "review-service:" + providers[lane],
                    "source": "evidence/" + lane, "source_sha256": sha("attribution " + lane), "result": "verified"}
                   for lane in LANES]
    for provider in helpers:
        row = helper_row(provider)
        requests.append({"identity": "helper-" + provider, "kind": "helper", "request_id": row["request_sha256"],
                         "source_sha256": sha("announce" + tag(provider)), "registration_sha256": "", "head": head})
        responses.append({"identity": "helper-" + provider, "outcome": "pass", "request_id": row["request_sha256"],
                          "source_sha256": row["row_sha256"], "head": head, "reason": "", "retracts": ""})
        attribution.append({"identity": "helper-" + provider, "provider": provider, "issuer": "ci-app:helper-workflow",
                            "source": row["run"], "source_sha256": row["row_sha256"], "result": "verified"})
    counted = sorted(LANES + tuple("helper-" + provider for provider in helpers))
    return {
        "schema": receipts.RECEIPT_SCHEMA, "registration": reg, "requests": requests, "responses": responses,
        "attribution": attribution, "helper_result": helper_result(reg, helpers),
        "ci": {"head": head, "checks": [
            {"name": "tests", "app": "ci-app", "conclusion": "success", "source_sha256": sha("check tests")},
            {"name": "rule15-helper-seat", "app": "ci-app", "conclusion": "success",
             "source_sha256": sha("check seat")}]},
        "veto_scan": {"head": head, "tool_sha256": sha("scanner"), "exit_code": 0, "ok": True, "clear": True,
                      "queue_complete": True, "output_sha256": sha("scan output")},
        "verdict": {"decision": "release", "counted": counted,
                    "platforms": sorted({providers[identity] for identity in counted})},
        "created_utc": CREATED}


def receipt(reg: dict | None = None, change=None, helpers: tuple[str, ...] = ("gamma",)) -> dict:
    """A sealed receipt over `reg`; `change` edits the fields before sealing."""
    fields = receipt_fields(reg or registration(), helpers)
    if change is not None:
        change(fields)
    return receipts.sealed(fields, "receipt_sha256")


def facts(record: dict, **changes: object) -> dict:
    digests = [entry["source_sha256"] for key in ("requests", "responses", "attribution") for entry in record[key]]
    digests += [check["source_sha256"] for check in record["ci"]["checks"]] + [record["veto_scan"]["output_sha256"]]
    reg = record["registration"]
    chain = changes.get("earlier")
    oldest = chain[-1] if type(chain) is list and chain and type(chain[-1]) is dict else record
    first = oldest.get("registration", {}).get("registration_sha256", reg["registration_sha256"])
    values = {"actual_base": reg["base"], "actual_head": reg["head"],
              "actual_change": copy.deepcopy({key: reg[key] for key in ("change_manifest_sha256", "diff_sha256",
                                                                          "diff_bytes", "paths")}),
              "installed": {key: reg[key] for key in ("classifier_sha256", "policy_sha256", "envelope_sha256",
                                                      "roster_sha256")},
              "roster_providers": {entry["identity"]: entry["provider"] for entry in reg["reviewers"]},
              "first_registration_sha256": first,
              "required_checks": [["tests", "ci-app"], ["rule15-helper-seat", "ci-app"]], "source_digests": digests}
    values.update(changes)
    return values


def changed(record: dict, name: str, **values: object) -> dict:
    """The caller fact `name` of `record` with some of its values replaced."""
    return {name: {**facts(record)[name], **values}}


def refusals(record: dict, **changes: object) -> list[str]:
    return receipts.release_refusals(record, **facts(record, **changes))


def edit(section: str, who: str, /, **values: object):
    def change(fields):
        for entry in fields[section]:
            if entry["identity"] == who:
                entry.update(values)
    return change


def drop(section: str, who: str, /):
    def change(fields):
        fields[section] = [entry for entry in fields[section] if entry["identity"] != who]
    return change


def add(section: str, /, **entry: object):
    def change(fields):
        fields[section].append(entry)
    return change


def uncount(*identities: str):
    def change(fields):
        counted = [identity for identity in fields["verdict"]["counted"] if identity not in identities]
        providers = {entry["identity"]: entry["provider"] for entry in fields["registration"]["reviewers"]}
        fields["verdict"] = {"decision": "release", "counted": counted,
                             "platforms": sorted({providers[identity] for identity in counted})}
    return change


def wait(fields):
    fields["verdict"] = {"decision": "wait", "counted": [], "platforms": []}


def ask_three(fields):
    reg = fields["registration"]
    fields["requests"].append({"identity": "reviewer-three", "kind": "bridge", "request_id": "review-reviewer-three",
                               "source_sha256": sha("request three"),
                               "registration_sha256": reg["registration_sha256"], "head": reg["head"]})


def three(outcome: str, text: str, **values: object):
    """A response of the alternate reviewer-three to the request of ask_three."""
    def change(fields):
        fields["responses"].append({"identity": "reviewer-three", "outcome": outcome,
                                    "request_id": "review-reviewer-three", "source_sha256": sha(text),
                                    "head": fields["registration"]["head"], "reason": "", "retracts": "", **values})
    return change


NEGATIVE_THREE = three("negative", "negative three")
RETRACT_THREE = three("retraction", "retraction three", retracts=sha("negative three"))
PASS_THREE = three("pass", "pass three")


# --------------------------------------------------------------------------------------------------
# canonical form and strict reading
# --------------------------------------------------------------------------------------------------


def test_canonical_form_is_the_magma_one():
    from waggledance.core.magma.canonical import canonical_json_bytes
    value = {"b": [3, 2, {"z": "ä", "a": None}], "a": True, "c": "x/y"}
    assert receipts.canonical_json(value) == canonical_json_bytes(value)


def test_seal_covers_every_other_field():
    record = receipts.sealed({"a": 1, "b": [1, 2]}, "seal")
    assert record["seal"] == sha('{"a":1,"b":[1,2]}')
    assert receipts.sealed(record, "seal") == record


@pytest.mark.parametrize("text", ['{"a": 1, "a": 2}', '{"a": NaN}', '{"a": 1.5}', '{"a": Infinity}', '{"a": 1e3}'])
def test_strict_reading_refuses(text):
    with pytest.raises(ValueError):
        receipts.loads_strict(text)


def test_strict_reading_accepts_a_plain_record():
    assert receipts.loads_strict('{"a": [1, "x", null, true]}') == {"a": [1, "x", None, True]}


@pytest.mark.parametrize("path", ["", "/abs", "a//b", "a/../b", "./a", "a/", "a\\b", "a\u0000b", "a​b",
                                  "é.md", "x" * 401, "\ud800", 7])
def test_path_refused(path):
    assert receipts.path_problem(path)


@pytest.mark.parametrize("path", ["a", "tools/rule15_receipts.py", "docs/ä.md", ".github/workflows/x.yml"])
def test_path_accepted(path):
    assert receipts.path_problem(path) == ""


# --------------------------------------------------------------------------------------------------
# release registration
# --------------------------------------------------------------------------------------------------


def test_registration_is_valid():
    assert receipts.registration_problems(registration()) == []
    built = receipts.build_registration(**{key: value for key, value in registration_fields().items()
                                           if key != "schema"})
    assert built == registration()


def test_build_registration_refuses_an_invalid_one():
    with pytest.raises(ValueError, match="independent reviewer"):
        receipts.build_registration(**registration_fields(author="reviewer-one"))


@pytest.mark.parametrize("key", sorted(registration_fields()) + ["registration_sha256"])
def test_registration_needs_every_key(key):
    record = registration()
    del record[key]
    assert says(receipts.registration_problems(record), "wrong keys")


def test_registration_refuses_an_unknown_key():
    record = receipts.sealed({**registration_fields(), "note": "x"}, "registration_sha256")
    assert says(receipts.registration_problems(record), "unknown ['note']")
    assert says(receipts.registration_problems([]), "is not an object")


def test_registration_refuses_an_edit_after_sealing():
    record = registration()
    record["diff_bytes"] += 1
    assert says(receipts.registration_problems(record), "does not match the record")


ONE_PATH = [{"path": "a", "scope": "s", "class": "b"}]
OLD_NEGATIVE = {"identity": "reviewer-one", "provider": "beta", "head": OLD_HEAD, "source_sha256": sha("old negative")}


@pytest.mark.parametrize("changes, text", [
    ({"schema": "wd.rule15.release-registration.v2"}, "schema"),
    ({"repository": "no-slash"}, "repository"),
    ({"pull_request": 0}, "pull_request"),
    ({"pull_request": True}, "pull_request"),
    ({"base": "A" * 40}, "base"),
    ({"head": "b" * 39}, "head"),
    ({"head": BASE}, "same commit"),
    ({"diff_sha256": "x" * 64}, "diff_sha256"),
    ({"diff_bytes": 0}, "diff_bytes"),
    ({"diff_bytes": 2 ** 53}, "diff_bytes"),
    ({"changed_paths": "2"}, "changed_paths"),
    ({"changed_paths": 3}, "does not classify every changed path"),
    ({"created_utc": "2026-02-30T10:00:00Z"}, "created_utc"),
    ({"created_utc": "2026-01-10 10:00:00"}, "created_utc"),
    ({"author": "Lane Author"}, "author"),
    ({"author": "reviewer-one"}, "wrote the change or is recused and is listed as an independent reviewer"),
    ({"author": "helper-gamma"}, "wrote the change or is recused and is listed as an independent reviewer"),
    ({"author": "lane-lead", "recusals": [{"identity": "lane-tools", "reason": "advised"}]},
     "independent reviewers cover fewer than 3 platforms"),
    ({"amendment_kind": "medium_step"}, "amendment_kind"),
    ({"amendment_kind": "large_step"}, "amendment_registration_sha256"),
    ({"amendment_kind": "large_step", "amendment_registration_sha256": sha("declaration")},
     "runner seats cover fewer than 3 platforms"),
    ({"amendment_registration_sha256": sha("x")}, "amendment_registration_sha256"),
    ({"supersedes_receipt_sha256": "not-a-digest"}, "supersedes_receipt_sha256"),
    ({"paths": []}, "paths is empty"),
    ({"paths": "docs"}, "paths is not a list"),
    ({"paths": [{"path": "b", "scope": "s", "class": "b"}, {"path": "a", "scope": "s", "class": "b"}]}, "not sorted"),
    ({"paths": ONE_PATH + ONE_PATH}, "not sorted"),
    ({"paths": [{"path": "a/../b", "scope": "s", "class": "b"}]}, "paths[0].path"),
    ({"paths": [{"path": "a", "scope": "Rule 15", "class": "b"}]}, "scope"),
    ({"paths": [{"path": "a", "scope": "s", "class": "c"}]}, "class"),
    ({"paths": [{"path": "a", "scope": "s"}]}, "wrong keys"),
    ({"paths": [{"path": "a", "scope": "s", "class": "a"}],
      "reviewers": [entry for entry in reviewers() if entry["identity"] != "reviewer-two"]}, "two requested RCO"),
    ({"reviewers": reviewers() + [reviewers()[2]]}, "listed twice"),
    ({"reviewers": [entry for entry in reviewers() if entry["role"] != "build_lead"]}, "one requested build_lead"),
    ({"reviewers": reviewers() + [{"identity": "lane-lead-two", "provider": "alpha", "role": "build_lead",
                                   "standing": "requested"}]}, "one requested build_lead"),
    ({"reviewers": reviewers() + [{"identity": "lane-tools-two", "provider": "alpha", "role": "build_tools",
                                   "standing": "alternate"}]}, "build_tools has no alternates"),
    ({"reviewers": [entry for entry in reviewers() if entry["role"] != "rco" or entry["standing"] == "alternate"]},
     "at least one requested RCO"),
    ({"reviewers": [entry for entry in reviewers() if entry["role"] != "helper"]}, "fewer than 3 platforms"),
    ({"reviewers": [{**entry, "standing": "alternate"} if entry["role"] == "helper" else entry
                    for entry in reviewers()]}, "fewer than 3 platforms"),
    ({"reviewers": [{**entry, "role": "judge"} if entry["role"] == "helper" else entry for entry in reviewers()]},
     "role"),
    ({"reviewers": [{**entry, "provider": "Gamma"} if entry["role"] == "helper" else entry for entry in reviewers()]},
     "provider"),
    ({"recusals": [{"identity": "reviewer-one", "reason": "wrote"}]}, "is recused and is listed as an independent"),
    ({"recusals": [{"identity": "lane-x", "reason": "busy"}]}, "reason"),
    ({"recusals": [{"identity": "lane-x", "reason": "wrote"}, {"identity": "lane-x", "reason": "advised"}]},
     "recusal is listed twice"),
    ({"carried_negatives": [OLD_NEGATIVE]}, "need the receipt they come from"),
    ({"supersedes_receipt_sha256": sha("earlier"), "carried_negatives": [OLD_NEGATIVE, OLD_NEGATIVE]},
     "carried_negatives is not sorted without repeats"),
    ({"supersedes_receipt_sha256": sha("earlier"), "carried_negatives": [{**OLD_NEGATIVE, "source_sha256": "short"}]},
     "carried_negatives[0]"),
])
def test_registration_refuses(changes, text):
    problems = receipts.registration_problems(registration(**changes))
    assert says(problems, text), problems


@pytest.mark.parametrize("changes", [
    {"paths": [{"path": "tools/gate.py", "scope": "rule15.policy-file", "class": "a"}]},
    {"supersedes_receipt_sha256": sha("earlier"), "carried_negatives": [OLD_NEGATIVE]},
    {"supersedes_receipt_sha256": sha("earlier"), "carried_negatives": [{**OLD_NEGATIVE, "head": HEAD}]},
    {"author": "lane-lead"},
    {"author": "lane-tools", "recusals": []},
    {"recusals": [{"identity": "lane-lead", "reason": "advised"}]},
    {"amendment_kind": "small_step"},
    {"amendment_kind": "large_step", "amendment_registration_sha256": sha("declaration"),
     "reviewers": reviewers() + [runner_seat("alpha"), runner_seat("beta")]},
])
def test_registration_accepts(changes):
    assert receipts.registration_problems(registration(**changes)) == []


# --------------------------------------------------------------------------------------------------
# release receipt: a well-formed record, and what a release needs
# --------------------------------------------------------------------------------------------------


def test_receipt_is_well_formed_and_supports_a_release():
    record = receipt()
    assert receipts.receipt_problems(record) == []
    assert refusals(record) == []
    assert receipts.build_receipt(**{key: value for key, value in receipt_fields(registration()).items()
                                     if key != "schema"}) == record


@pytest.mark.parametrize("key", sorted(receipt_fields(registration())) + ["receipt_sha256"])
def test_receipt_needs_every_key(key):
    record = receipt()
    del record[key]
    assert says(receipts.receipt_problems(record), "wrong keys")
    assert says(receipts.release_refusals(record, **facts(receipt())), "wrong keys")


def test_receipt_refuses_an_edit_after_sealing():
    record = receipt()
    record["verdict"]["counted"].remove("reviewer-two")
    assert says(receipts.receipt_problems(record), "receipt_sha256 does not match")
    assert says(receipts.release_refusals(record, **facts(receipt())), "receipt_sha256 does not match")


def test_receipt_refuses_an_edited_registration_inside_it():
    record = receipt()
    record["registration"]["diff_bytes"] += 1
    assert says(receipts.receipt_problems(record), "registration_sha256 does not match")


def test_actual_base_and_head_must_be_the_registered_ones():
    record = receipt()
    assert says(refusals(record, actual_head=OLD_HEAD), "actual base or head")
    assert says(refusals(record, actual_base=OLD_HEAD), "actual base or head")


@pytest.mark.parametrize("changes", [
    {"actual_head": "main"}, {"actual_base": None}, {"required_checks": [["tests"]]}, {"required_checks": "tests"},
    {"required_checks": [["tests", 1]]}, {"required_checks": [[" tests", "ci-app"]]},
    {"required_checks": [("tests", "ci-app")]}, {"source_digests": "all"}, {"source_digests": [1]},
    {"earlier": "none"}, {"actual_change": None}, {"actual_change": {}}, {"installed": {}}, {"installed": []},
    {"roster_providers": []}, {"roster_providers": {"Bad Name": "alpha"}}, {"roster_providers": {"lane-lead": 1}},
    {"first_registration_sha256": "first"}, {"first_registration_sha256": None},
    {"actual_change": {"diff_bytes": 0}}, {"actual_change": {"diff_bytes": True}}, {"actual_change": {"paths": "all"}},
    {"actual_change": {"paths": [["docs/a.md"]]}}, {"actual_change": {"paths": [{"path": "docs/a.md", "scope": "x"}]}},
    {"actual_change": {"paths": [{"path": "docs/a.md", "scope": "x", "class": 1}]}},
    {"actual_change": {"diff_sha256": "abc"}}, {"installed": {"policy_sha256": "now"}},
    {"installed": {"extra_sha256": "0" * 64}},
])
def test_unusable_caller_facts_are_refused(changes):
    record = receipt()
    for name in ("actual_change", "installed"):                 # a part of a fact replaces that part only
        if type(changes.get(name)) is dict and changes[name]:
            changes = changed(record, name, **changes[name])
    assert refusals(record, **changes) == ["the caller's facts are not usable"]


def rows(*entries: tuple[str, str, str]) -> list[dict]:
    return [{"path": path, "scope": scope, "class": kind} for path, scope, kind in entries]


A_ROW, B_ROW = ("docs/a.md", "rule15.bridge-list", "b"), ("tools/b.py", "rule15.bridge-list", "b")


@pytest.mark.parametrize("values, text", [
    ({"change_manifest_sha256": sha("other manifest")}, "change manifest read now"),
    ({"diff_sha256": sha("other diff")}, "full diff read now"),
    ({"diff_bytes": 1235}, "size of the full diff read now"),
    ({"paths": rows(A_ROW)}, "path, scope and class rows"),
    ({"paths": rows(A_ROW, B_ROW, ("tools/c.py", "rule15.bridge-list", "b"))}, "path, scope and class rows"),
    ({"paths": rows(A_ROW, B_ROW, B_ROW)}, "path, scope and class rows"),
    ({"paths": rows(A_ROW, ("tools/B.py", "rule15.bridge-list", "b"))}, "path, scope and class rows"),
    ({"paths": rows(A_ROW, ("tools/b.py", "rule15.mind-list", "b"))}, "path, scope and class rows"),
    ({"paths": rows(A_ROW, ("tools/b.py", "rule15.bridge-list", "a"))}, "path, scope and class rows"),
])
def test_the_change_the_caller_reads_now_must_be_the_registered_one(values, text):
    record = receipt()
    problems = refusals(record, **changed(record, "actual_change", **values))
    assert says(problems, text) and len(problems) == 1, problems


def test_the_caller_may_give_its_path_rows_in_any_order():
    record = receipt()
    assert refusals(record, **changed(record, "actual_change", paths=rows(B_ROW, A_ROW))) == []


@pytest.mark.parametrize("key", ["classifier_sha256", "policy_sha256", "envelope_sha256", "roster_sha256"])
def test_what_is_installed_now_must_be_what_was_registered(key):
    record = receipt()
    problems = refusals(record, **changed(record, "installed", **{key: sha("installed later")}))
    assert problems == [f"the installed {key[:-7]} is not the registered one"]


def test_the_installed_roster_must_give_every_reviewer_its_registered_provider():
    record = receipt()
    roster = facts(record)["roster_providers"]
    assert refusals(record, roster_providers={**roster, "lane-elsewhere": "delta"}) == []
    renamed = refusals(record, roster_providers={**roster, "helper-gamma": "beta"})
    assert renamed == ["the installed roster does not give helper-gamma the provider gamma"]
    unknown = {identity: provider for identity, provider in roster.items() if identity != "reviewer-three"}
    assert says(refusals(record, roster_providers=unknown), "does not give reviewer-three the provider beta")


def test_a_concept_source_is_a_recusal_reason():
    reason = registration(recusals=[{"identity": "lane-designer", "reason": "concept_source"}])
    assert receipts.registration_problems(reason) == []
    other = registration(recusals=[{"identity": "lane-designer", "reason": "friend"}])
    assert says(receipts.registration_problems(other), "recusals[0].reason is not valid")


def test_a_wait_is_a_well_formed_record_and_never_a_release():
    record = receipt(change=wait)
    assert receipts.receipt_problems(record) == []
    assert says(refusals(record), "records a wait")


def test_a_recorded_release_must_be_supported_by_the_record_itself():
    fewer = uncount("reviewer-two", "helper-gamma")
    problems = receipts.receipt_problems(receipt(change=fewer))
    assert says(problems, "not supported by the recorded evidence") and says(problems, "2 platforms are counted")
    fields = receipt_fields(registration())
    fewer(fields)
    with pytest.raises(ValueError, match="platforms"):
        receipts.build_receipt(**{key: value for key, value in fields.items() if key != "schema"})


def test_two_lanes_of_one_provider_are_one_platform():
    def claim(fields):
        fields["verdict"] = {"decision": "release", "counted": sorted(LANES), "platforms": ["alpha", "beta", "gamma"]}
    problems = refusals(receipt(change=claim))
    assert says(problems, "recorded platforms are not the providers") and says(problems, "2 platforms are counted")


@pytest.mark.parametrize("change, text", [
    (drop("requests", "reviewer-one"), "answers a request that is not recorded"),
    (edit("requests", "reviewer-one", registration_sha256=sha("another registration")),
     "does not quote this registration"),
    (edit("requests", "reviewer-one", registration_sha256=""), "does not quote this registration"),
    (edit("requests", "helper-gamma", registration_sha256=sha("x")), "does not quote this registration"),
    (edit("requests", "reviewer-one", head=OLD_HEAD), "names another head"),
    (edit("requests", "reviewer-one", kind="helper"), "wrong kind"),
    (edit("requests", "helper-gamma", kind="bridge"), "wrong kind"),
    (edit("requests", "reviewer-one", identity="reviewer-nine"), "not in the registered reviewer set"),
    (edit("requests", "reviewer-one", request_id="review-reviewer-two", identity="reviewer-two"), "repeats a request"),
    (edit("responses", "reviewer-one", head=OLD_HEAD), "names another head"),
    (edit("responses", "reviewer-one", identity="reviewer-nine"), "not in the registered reviewer set"),
    (edit("responses", "reviewer-one", request_id="another-request"), "answers a request that is not recorded"),
    (edit("responses", "reviewer-one", source_sha256=sha("pass reviewer-two")), "cite the same source"),
    (edit("responses", "reviewer-one", retracts=sha("something")), "is not a retraction"),
    (edit("responses", "reviewer-one", outcome="invalid"), "has 0 explicit passes"),
    (edit("responses", "reviewer-one", outcome="timeout"), "has 0 explicit passes"),
    (edit("responses", "reviewer-one", outcome="negative"), "unresolved negative from reviewer-one"),
    (edit("responses", "reviewer-one", outcome="recusal", reason="advised"), "wrote the change or is recused"),
    (edit("responses", "reviewer-one", outcome="recusal"), "gives no recusal reason"),
    (edit("responses", "reviewer-one", outcome="maybe"), "responses[2] is not valid"),
    (drop("responses", "lane-tools"), "lane-tools is counted and has 0 explicit passes"),
    (add("responses", identity="reviewer-one", outcome="pass", request_id="review-reviewer-one",
         source_sha256=sha("second pass"), head=HEAD, reason="", retracts=""), "has 2 explicit passes"),
    (add("responses", identity="reviewer-one", outcome="invalid", request_id="review-reviewer-one",
         source_sha256=sha("garbled"), head=HEAD, reason="", retracts=""), "not a valid verdict"),
    (drop("attribution", "reviewer-one"), "without verified attribution"),
    (edit("attribution", "reviewer-one", result="stale"), "without verified attribution"),
    (edit("attribution", "reviewer-one", result="mismatched"), "without verified attribution"),
    (edit("attribution", "reviewer-one", provider="alpha"), "another provider than the registration"),
    (edit("attribution", "reviewer-one", identity="reviewer-two"), "two attribution entries"),
    (edit("attribution", "reviewer-one", identity="reviewer-nine"), "outside the registered reviewer set"),
    (edit("attribution", "reviewer-one", issuer=""), "attribution[2] is not valid"),
    (both(ask_three, NEGATIVE_THREE), "unresolved negative from reviewer-three"),
    (NEGATIVE_THREE, "answers a request that is not recorded"),
    (both(ask_three, NEGATIVE_THREE,
          add("responses", identity="reviewer-two", outcome="retraction", request_id="review-reviewer-two",
              source_sha256=sha("retraction"), head=HEAD, reason="", retracts=sha("negative three"))),
     "retracts nothing that reviewer-two answered negative"),
    (add("responses", identity="helper-gamma", outcome="retraction", request_id=sha("helper-request"),
         source_sha256=sha("helper retraction"), head=HEAD, reason="", retracts=sha("row")),
     "a helper answer at a head is final"),
    (uncount("reviewer-one", "reviewer-two"), "no RCO pass is counted"),
])
def test_release_refused_on_requests_responses_and_attribution(change, text):
    problems = refusals(receipt(change=change))
    assert says(problems, text), problems


def test_a_retracted_negative_no_longer_blocks():
    record = receipt(change=both(ask_three, NEGATIVE_THREE, RETRACT_THREE))
    assert receipts.open_negatives(record) == []
    assert refusals(record) == []


def test_a_retraction_must_have_been_re_read_even_from_an_uncounted_reviewer():
    record = receipt(change=both(ask_three, NEGATIVE_THREE, RETRACT_THREE))
    digests = [digest for digest in facts(record)["source_digests"] if digest != sha("retraction three")]
    assert says(refusals(record, source_digests=digests), "a retraction from reviewer-three cites a source")


def test_a_counted_reviewer_may_pass_after_retracting_its_own_negative():
    earlier = {"identity": "reviewer-one", "outcome": "negative", "request_id": "review-reviewer-one",
               "source_sha256": sha("negative one"), "head": HEAD, "reason": "", "retracts": ""}
    retraction = {**earlier, "outcome": "retraction", "source_sha256": sha("retraction one"),
                  "retracts": sha("negative one")}
    assert refusals(receipt(change=both(add("responses", **earlier), add("responses", **retraction)))) == []
    assert says(refusals(receipt(change=add("responses", **earlier))), "unretracted negative")


def test_a_recusal_recorded_by_the_gate_needs_no_request_and_no_re_read():
    late = {"identity": "reviewer-three", "outcome": "recusal", "request_id": "", "source_sha256": sha("recusal"),
            "head": HEAD, "reason": "advised", "retracts": ""}
    record = receipt(change=add("responses", **late))
    digests = [digest for digest in facts(record)["source_digests"] if digest != sha("recusal")]
    assert refusals(record, source_digests=digests) == []


def test_the_author_may_hold_a_build_seat_and_is_never_counted():
    reg = registration(author="lane-lead")
    assert says(refusals(receipt(reg)), "lane-lead is counted and wrote the change or is recused")
    assert refusals(receipt(reg, change=uncount("lane-lead"))) == []
    silent = both(uncount("lane-lead"), drop("responses", "lane-lead"))
    assert says(refusals(receipt(reg, change=silent)), "lane-lead holds the build_lead seat and has 0 explicit passes")
    unproven = both(uncount("lane-lead"), drop("attribution", "lane-lead"))
    assert says(refusals(receipt(reg, change=unproven)), "holds the build_lead seat without verified attribution")


def test_a_build_seat_that_is_not_counted_still_needs_its_sources_re_read():
    record = receipt(registration(author="lane-lead"), change=uncount("lane-lead"))
    digests = [digest for digest in facts(record)["source_digests"] if digest != sha("attribution lane-lead")]
    assert says(refusals(record, source_digests=digests), "the attribution of lane-lead cites a source")


def test_a_recused_build_seat_cannot_carry_its_platform():
    reg = registration(recusals=[{"identity": "lane-tools", "reason": "advised"}], author="lane-author")
    assert says(refusals(receipt(reg)), "lane-tools is counted and wrote the change or is recused")
    assert refusals(receipt(reg, change=uncount("lane-tools"))) == []
    both_out = registration(author="lane-lead", recusals=[{"identity": "lane-tools", "reason": "advised"}])
    assert says(receipts.registration_problems(both_out), "fewer than 3 platforms")


@pytest.mark.parametrize("source", ["a request to", "a pass from", "the attribution of", "the check", "the veto scan"])
def test_every_cited_source_must_have_been_re_read(source):
    record = receipt()
    full = facts(record)["source_digests"]
    for digest in full:
        problems = refusals(record, source_digests=[item for item in full if item != digest])
        assert says(problems, "was not re-read"), digest
    assert says(refusals(record, source_digests=[]), source)


# --------------------------------------------------------------------------------------------------
# release receipt: the helper seat
# --------------------------------------------------------------------------------------------------


def helper(**values: object):
    def change(fields):
        fields["helper_result"].update(values)
    return change


def seat(**values: object):
    def change(fields):
        fields["helper_result"]["seats"]["gamma"].update(values)
    return change


def row(**values: object):
    def change(fields):
        fields["helper_result"]["seats"]["gamma"]["evidence"][0].update(values)
    return change


def no_helper_result(fields):
    fields["helper_result"] = None


def unread(fields):
    fields["helper_result"]["unread"] = "the store could not be read"


def two_rows(fields):
    fields["helper_result"]["seats"]["gamma"]["evidence"].append(helper_row())


def short_row(fields):
    del fields["helper_result"]["seats"]["gamma"]["evidence"][0]["signer_commit"]


@pytest.mark.parametrize("change, text", [
    (no_helper_result, "holds no helper seat result"),
    (helper(schema="wd.rule15.helper-seat.v0"), "not a helper seat result"),
    (helper(base=OLD_HEAD), "another base or head"),
    (helper(head=OLD_HEAD), "another base or head"),
    (helper(change_manifest_sha256=sha("other manifest")), "another change manifest"),
    (helper(claimed=False), "not claimed and enabled"),
    (helper(enabled=False), "not claimed and enabled"),
    (helper(blocked=True), "blocked, negative or anomalous"),
    (helper(anomalies=["announced attempts and attested rows do not match"]), "blocked, negative or anomalous"),
    (helper(counted_platforms=[]), "did not count this platform"),
    (helper(seats={}), "is not a pass"),
    (helper(seats="none"), "is not a pass"),
    (unread, "was not read"),
    (seat(state="open"), "is not a pass"),
    (seat(state="negative"), "blocked, negative or anomalous"),
    (seat(state="negative"), "unresolved negative from helper-gamma"),
    (seat(state="anomaly"), "blocked, negative or anomalous"),
    (seat(platform="Delta"), "did not count this platform"),
    (seat(evidence=[]), "exactly one pass row"),
    (two_rows, "exactly one pass row"),
    (short_row, "exactly one pass row"),
    (row(outcome="negative"), "exactly one pass row"),
    (row(diff_sha256=sha("another diff")), "another diff than the registered one"),
    (row(diff_bytes=1235), "another diff than the registered one"),
    (row(signer_commit="main"), "evidence row is not complete"),
    (row(run=""), "evidence row is not complete"),
    (row(row_sha256=sha("another row")), "not the row that the helper verifier counted"),
    (row(request_sha256=sha("another request")), "not the row that the helper verifier counted"),
    (edit("attribution", "helper-gamma", source="evidence/relayed-copy"), "does not point at the counted run and row"),
    (edit("attribution", "helper-gamma", source_sha256=sha("summary")), "does not point at the counted run and row"),
    (edit("responses", "helper-gamma", source_sha256=sha("a relayed answer")),
     "not the row that the helper verifier counted"),
])
def test_release_refused_on_the_helper_seat(change, text):
    problems = refusals(receipt(change=change))
    assert says(problems, text), problems


def test_a_negative_helper_seat_blocks_even_when_the_helper_is_not_counted():
    record = receipt(change=both(seat(state="negative"), row(outcome="negative"), uncount("helper-gamma")))
    problems = refusals(record)
    assert says(problems, "blocked, negative or anomalous") and says(problems, "unresolved negative from helper-gamma")
    assert receipts.open_negatives(record) == [
        {"identity": "helper-gamma", "provider": "gamma", "head": HEAD, "source_sha256": sha("row")}]


def test_a_negative_helper_seat_without_a_usable_row_is_still_an_open_negative():
    record = receipt(change=both(seat(state="negative", evidence=[]), wait))
    found = receipts.open_negatives(record)
    assert len(found) == 1 and found[0]["identity"] == "helper-gamma"
    assert found[0]["source_sha256"] == receipts.digest_of(record["helper_result"]["seats"]["gamma"])


# --------------------------------------------------------------------------------------------------
# release receipt: roles, class a, amendments, checks, veto scan
# --------------------------------------------------------------------------------------------------


def test_one_rco_is_enough_for_class_b_and_two_are_needed_for_class_a():
    assert refusals(receipt(change=uncount("reviewer-two"))) == []
    reg = registration(paths=[{"path": "configs/rule15_policy.json", "scope": "rule15.policy-file", "class": "a"}])
    assert refusals(receipt(reg)) == []
    assert says(refusals(receipt(reg, change=uncount("reviewer-two"))), "two counted RCO passes")


def test_an_amendment_needs_a_pass_from_every_asked_platform():
    wider = reviewers() + [runner_seat("delta")]
    problems = refusals(receipt(registration(amendment_kind="small_step", reviewers=wider)))
    assert says(problems, "every asked platform; delta has none"), problems
    assert refusals(receipt(registration(amendment_kind="small_step"))) == []
    assert refusals(receipt(registration(reviewers=wider))) == []


def test_a_check_keeps_the_name_the_host_shows():
    name = "Tests / unit (ubuntu-latest, 3.13)"
    record = receipt(change=check("tests", name=name))
    required = [[name, "ci-app"], ["rule15-helper-seat", "ci-app"]]
    assert refusals(record, required_checks=required) == []
    assert says(refusals(record), "required check tests is not recorded")
    assert says(receipts.receipt_problems(receipt(change=check("tests", name="tests\n"))), "checks[0] is not valid")


def test_a_build_seat_that_wrote_an_amendment_is_not_an_asked_platform():
    seats = [{**entry, "provider": "delta"} if entry["role"] in receipts.BUILD_ROLES else entry
             for entry in reviewers()] + [runner_seat("alpha")]
    recused = [{"identity": "lane-tools", "reason": "advised"}]
    reg = registration(amendment_kind="small_step", reviewers=seats, author="lane-lead", recusals=recused)
    record = receipt(reg, helpers=("alpha", "gamma"), change=uncount("lane-lead", "lane-tools"))
    assert refusals(record) == []                      # delta concurs through its build seats, reviews nothing
    asked = registration(amendment_kind="small_step", reviewers=seats, author="lane-lead", recusals=[])
    silent = receipt(asked, helpers=("alpha", "gamma"), change=uncount("lane-lead", "lane-tools"))
    assert says(refusals(silent), "every asked platform; delta has none")


def test_an_asked_alternate_platform_counts_as_asked_for_an_amendment():
    reg = registration(amendment_kind="tightening", reviewers=reviewers() + [runner_seat("delta", "alternate")])
    assert refusals(receipt(reg)) == []
    asked = add("requests", identity="helper-delta", kind="helper", request_id=sha("delta request"),
                source_sha256=sha("delta announce"), registration_sha256="", head=HEAD)
    assert says(refusals(receipt(reg, change=asked)), "delta has none")


def large_step_registration() -> dict:
    return registration(amendment_kind="large_step", amendment_registration_sha256=sha("declaration"),
                        reviewers=reviewers() + [runner_seat("alpha"), runner_seat("beta")])


def test_on_a_large_step_only_runner_seats_count_as_platforms():
    reg, runners = large_step_registration(), ("alpha", "beta", "gamma")
    assert refusals(receipt(reg, helpers=runners)) == []
    without = receipt(reg, helpers=runners, change=uncount("helper-beta"))
    problems = refusals(without)
    assert says(problems, "2 platforms are counted; 3 are needed from runner seats on a large step"), problems
    lanes_only = receipt(reg, helpers=("gamma",))
    assert says(refusals(lanes_only), "1 platforms are counted; 3 are needed from runner seats on a large step")


def test_on_a_large_step_a_lane_pass_does_not_answer_for_its_platform():
    seats = reviewers() + [runner_seat("alpha"), runner_seat("delta")]        # beta has lanes and no runner seat
    reg = registration(amendment_kind="large_step", amendment_registration_sha256=sha("declaration"), reviewers=seats)
    def runner_platforms(fields):
        fields["verdict"]["platforms"] = ["alpha", "delta", "gamma"]

    problems = refusals(receipt(reg, helpers=("alpha", "delta", "gamma"), change=runner_platforms))
    assert problems == ["an amendment needs a pass from every asked platform; beta has none from a runner seat"]
    small = registration(amendment_kind="small_step", reviewers=seats)
    assert refusals(receipt(small, helpers=("alpha", "delta", "gamma"))) == []


def ci(**values: object):
    def change(fields):
        fields["ci"].update(values)
    return change


def check(which: str, /, **values: object):
    def change(fields):
        for entry in fields["ci"]["checks"]:
            if entry["name"] == which:
                entry.update(values)
    return change


def scan(**values: object):
    def change(fields):
        fields["veto_scan"].update(values)
    return change


@pytest.mark.parametrize("change, text", [
    (ci(head=OLD_HEAD), "checks are for another head"),
    (ci(checks=[]), "required check tests is not recorded"),
    (check("tests", conclusion="failure"), "required check tests is not recorded"),
    (check("tests", conclusion="neutral"), "required check tests is not recorded"),
    (check("rule15-helper-seat", app="lane-login"), "required check rule15-helper-seat is not recorded"),
    (scan(head=OLD_HEAD), "veto scan is for another head"),
    (scan(exit_code=1), "not clear, complete and successful"),
    (scan(ok=False), "not clear, complete and successful"),
    (scan(clear=False), "not clear, complete and successful"),
    (scan(queue_complete=False), "not clear, complete and successful"),
    (scan(clear="yes"), "veto_scan is not valid"),
])
def test_release_refused_on_checks_and_veto_scan(change, text):
    problems = refusals(receipt(change=change))
    assert says(problems, text), problems


def test_the_caller_must_name_the_required_checks():
    record = receipt()
    assert says(refusals(record, required_checks=[]), "no required check was named")
    assert says(refusals(record, required_checks=[["tests", "ci-app"], ["lint", "ci-app"]]), "required check lint")
    assert says(refusals(record, required_checks=[["tests", "lane-login"]]), "required check tests")


# --------------------------------------------------------------------------------------------------
# a new registration: negatives are carried until they are resolved
# --------------------------------------------------------------------------------------------------

CARRIED = [{"identity": "reviewer-three", "provider": "beta", "head": OLD_HEAD, "source_sha256": sha("negative three")}]


def earlier_receipt(head: str = OLD_HEAD) -> dict:
    """The receipt at an earlier registration: reviewer-three was asked and answered negative."""
    return receipt(registration(head=head), change=both(ask_three, NEGATIVE_THREE, wait))


def successor(before: dict, carried: list[dict], **changes: object) -> dict:
    return registration(supersedes_receipt_sha256=before["receipt_sha256"], carried_negatives=carried, **changes)


def test_the_earlier_receipt_is_well_formed_and_holds_one_open_negative():
    before = earlier_receipt()
    assert receipts.receipt_problems(before) == []
    assert receipts.open_negatives(before) == CARRIED


def test_a_carried_negative_blocks_until_its_author_resolves_it():
    before = earlier_receipt()
    reg = successor(before, CARRIED)
    assert says(refusals(receipt(reg), earlier=[before]), "unresolved negative from reviewer-three")
    assert refusals(receipt(reg, change=both(ask_three, PASS_THREE)), earlier=[before]) == []
    assert refusals(receipt(reg, change=both(ask_three, RETRACT_THREE)), earlier=[before]) == []


def test_a_negative_cannot_be_left_behind_by_registering_again():
    before = earlier_receipt()
    record = receipt(successor(before, []))
    assert says(refusals(record, earlier=[before]), "was not carried over from earlier receipt 1")
    assert says(refusals(record), "superseded registration was not supplied")
    assert says(refusals(record, earlier=[receipt(change=wait)]), "earlier receipt 1 is not the one")
    broken = copy.deepcopy(before)
    broken["responses"].pop()
    assert says(refusals(record, earlier=[broken]), "earlier receipt 1 is not well formed")
    assert says(refusals(record, earlier=[before, before]), "more earlier receipts were supplied")
    assert says(refusals(receipt(), earlier=[before]), "more earlier receipts were supplied")


def test_a_carried_negative_must_be_the_exact_open_one():
    before = earlier_receipt()
    other_head = [{**CARRIED[0], "head": MID_HEAD}]
    assert says(refusals(receipt(successor(before, other_head)), earlier=[before]), "was not carried over")


def test_the_receipts_must_start_at_the_first_registration_the_caller_knows():
    record = receipt()
    text = "do not start at the first registration"
    assert says(refusals(record, first_registration_sha256=sha("an earlier registration")), text)
    first = earlier_receipt()
    later = receipt(successor(first, CARRIED), change=both(ask_three, PASS_THREE))
    assert refusals(later, earlier=[first]) == []
    own = later["registration"]["registration_sha256"]
    assert says(refusals(later, earlier=[first], first_registration_sha256=own), text)


def test_an_overtaken_receipt_is_refused_only_when_the_caller_supplies_its_whole_history():
    first = earlier_receipt()
    newer = receipt(successor(first, CARRIED, head=MID_HEAD), change=wait)        # the history: first, then newer
    overtaken = receipt(successor(first, CARRIED), change=both(ask_three, PASS_THREE))
    assert says(refusals(overtaken, earlier=[newer, first]), "earlier receipt 1 is not the one")
    assert refusals(overtaken, earlier=[first]) == []        # its own chain alone does not show it is overtaken


def test_a_negative_cannot_be_dropped_through_a_registration_in_between():
    first = earlier_receipt()
    middle = receipt(successor(first, [], head=MID_HEAD), change=wait)
    last = receipt(successor(middle, []))
    assert says(refusals(last, earlier=[middle, first]), "was not carried over from earlier receipt 2")
    assert says(refusals(last, earlier=[middle]), "superseded registration was not supplied")
    kept = receipt(successor(first, CARRIED, head=MID_HEAD), change=wait)
    resolved = receipt(successor(kept, CARRIED), change=both(ask_three, PASS_THREE))
    assert refusals(resolved, earlier=[kept, first]) == []


def test_a_successor_must_be_for_the_same_pull_request():
    before = earlier_receipt()
    record = receipt(successor(before, CARRIED, pull_request=42), change=both(ask_three, PASS_THREE))
    assert says(refusals(record, earlier=[before]), "earlier receipt 1 is for another pull request")


def test_a_carried_negative_of_a_dropped_reviewer_stays_open():
    before = earlier_receipt()
    without = [entry for entry in reviewers() if entry["identity"] != "reviewer-three"]
    record = receipt(successor(before, CARRIED, reviewers=without))
    assert says(refusals(record, earlier=[before]), "unresolved negative from reviewer-three")


def test_at_the_same_head_only_a_retraction_resolves_a_lane_negative():
    before = earlier_receipt(head=HEAD)
    same_head = [{**CARRIED[0], "head": HEAD}]
    reg = successor(before, same_head)
    passed = receipt(reg, change=both(ask_three, PASS_THREE))
    assert says(refusals(passed, earlier=[before]), "unresolved negative from reviewer-three")
    assert refusals(receipt(reg, change=both(ask_three, RETRACT_THREE)), earlier=[before]) == []


def test_a_runner_negative_is_carried_and_is_final_at_its_own_head():
    negative_row = both(seat(state="negative"), row(outcome="negative", row_sha256=sha("old row")), wait)
    before = receipt(registration(head=OLD_HEAD), change=negative_row)
    carried = [{"identity": "helper-gamma", "provider": "gamma", "head": OLD_HEAD, "source_sha256": sha("old row")}]
    assert receipts.open_negatives(before) == carried
    assert says(refusals(receipt(successor(before, [])), earlier=[before]), "was not carried over")
    assert refusals(receipt(successor(before, carried)), earlier=[before]) == []      # it passes at the new head
    same = receipt(registration(), change=negative_row)
    final = [{**carried[0], "head": HEAD}]
    problems = refusals(receipt(successor(same, final)), earlier=[same])
    assert says(problems, "unresolved negative from helper-gamma"), problems
    withdrawn = add("responses", identity="helper-gamma", outcome="retraction", request_id=sha("helper-request"),
                    source_sha256=sha("helper retraction"), head=HEAD, reason="", retracts=sha("old row"))
    record = receipt(successor(same, final), change=withdrawn)
    assert says(receipts.receipt_problems(record), "a helper answer at a head is final")
    assert receipts.open_negatives(record) == final        # the list does not depend on the shape check alone


# --------------------------------------------------------------------------------------------------
# amendment registration
# --------------------------------------------------------------------------------------------------

CONFIRMERS = [{"identity": "confirm-" + provider, "provider": provider} for provider in ("alpha", "beta", "gamma")]


def amendment_registration_fields(**changes: object) -> dict:
    fields = {
        "schema": receipts.AMENDMENT_REGISTRATION_SCHEMA, "parent_policy_sha256": sha("policy"),
        "candidate_policy_sha256": sha("candidate"), "envelope_sha256": sha("envelope"),
        "harness_sha256": sha("harness"), "measure": "usefulness_score", "direction": "higher",
        "cohort_rule_sha256": sha("cohort rule"), "baseline_start_utc": "2026-01-01T00:00:00Z",
        "baseline_end_utc": "2026-01-10T00:00:00Z", "observation_start_utc": "2026-01-11T00:00:00Z",
        "observation_end_utc": "2026-01-25T00:00:00Z", "minimum_exposure": 5, "threshold_numerator": 1,
        "threshold_denominator": 20,
        "guard_tolerances": [{"guard": guard, "max_failures": 0} for guard in receipts.GUARDS],
        "confirmers": copy.deepcopy(CONFIRMERS), "trial_deadline_utc": "2026-01-26T00:00:00Z",
        "registered_utc": "2026-01-10T12:00:00Z"}
    fields.update(changes)
    return fields


def amendment_registration(**changes: object) -> dict:
    return receipts.sealed(amendment_registration_fields(**changes), "registration_sha256")


def test_amendment_registration_is_valid():
    record = amendment_registration()
    assert receipts.amendment_registration_problems(record, envelope_measures=MEASURES) == []
    fields = {key: value for key, value in amendment_registration_fields().items() if key != "schema"}
    assert receipts.build_amendment_registration(envelope_measures=MEASURES, **fields) == record
    with pytest.raises(ValueError, match="signed envelope"):
        receipts.build_amendment_registration(envelope_measures={"merged_changes": "higher"}, **fields)


@pytest.mark.parametrize("measures", [{}, None, ["usefulness_score"], {"usefulness_score": "up"},
                                      {"Bad Key": "higher"}])
def test_unusable_envelope_measures_are_refused(measures):
    # each of these is refused before the record is read
    expected = ["the caller's envelope measures are not usable"]
    assert receipts.amendment_registration_problems(amendment_registration(), envelope_measures=measures) == expected
    assert receipts.amendment_problems(amendment(), envelope_measures=measures) == expected


@pytest.mark.parametrize("changes, text", [
    ({"candidate_policy_sha256": sha("policy")}, "candidate policy is the parent policy"),
    ({"measure": "merged_changes"}, "not the ones in the signed envelope"),
    ({"direction": "lower"}, "not the ones in the signed envelope"),
    ({"direction": "sideways"}, "direction"),
    ({"harness_sha256": "pinned"}, "harness_sha256"),
    ({"baseline_end_utc": "2026-01-01T00:00:00Z"}, "baseline window is empty"),
    ({"observation_end_utc": "2026-01-11T00:00:00Z"}, "observation window is empty"),
    ({"registered_utc": "2026-01-12T00:00:00Z"}, "starts before the registration"),
    ({"trial_deadline_utc": "2026-01-24T00:00:00Z"}, "deadline is before the end"),
    ({"minimum_exposure": 0}, "minimum_exposure"),
    ({"threshold_numerator": 0}, "threshold_numerator"),
    ({"threshold_denominator": 0}, "threshold_denominator"),
    ({"guard_tolerances": [{"guard": guard, "max_failures": 0} for guard in receipts.GUARDS[1:]]}, "every guard"),
    ({"guard_tolerances": [{"guard": guard, "max_failures": 0} for guard in receipts.GUARDS + receipts.GUARDS[:1]]},
     "every guard"),
    ({"guard_tolerances": [{"guard": guard, "max_failures": 1 if guard == "planted_defects_not_admitted" else 0}
                           for guard in receipts.GUARDS]}, "never tolerated"),
    ({"guard_tolerances": [{"guard": guard, "max_failures": -1 if guard == "rollback_succeeds" else 0}
                           for guard in receipts.GUARDS]}, "is not a count"),
    ({"confirmers": CONFIRMERS[:2]}, "confirmers cover fewer than 3 platforms"),
    ({"confirmers": CONFIRMERS[:2] + [{"identity": "confirm-other", "provider": "beta"}]}, "fewer than 3 platforms"),
    ({"confirmers": CONFIRMERS[::-1]}, "confirmers are not sorted"),
    ({"confirmers": CONFIRMERS + CONFIRMERS[2:]}, "confirmers are not sorted"),
    ({"confirmers": [{"identity": "Confirm Alpha", "provider": "alpha"}] + CONFIRMERS[1:]}, "confirmers[0]"),
])
def test_amendment_registration_refuses(changes, text):
    problems = receipts.amendment_registration_problems(amendment_registration(**changes), envelope_measures=MEASURES)
    assert says(problems, text), problems


def test_amendment_registration_refuses_an_edit_after_sealing():
    record = amendment_registration()
    record["threshold_numerator"] = 2
    assert says(receipts.amendment_registration_problems(record, envelope_measures=MEASURES), "does not match")


# --------------------------------------------------------------------------------------------------
# policy drift
# --------------------------------------------------------------------------------------------------


def test_policy_drift_lists_what_changed_and_only_that():
    signed = {"bridge_reporting_list": ["a.py", "b.py"], "enrolled_classes": [], "retry_limit": 2}
    current = {"bridge_reporting_list": ["a.py", "c.py"], "enrolled_classes": [], "retry_limit": 3}
    drift = receipts.policy_drift(signed, current)
    assert drift["changes"] == [{"key": "bridge_reporting_list", "added": ["c.py"], "removed": ["b.py"]},
                                {"key": "retry_limit", "signed": 2, "current": 3}]
    assert drift["drift_sha256"] == receipts.digest_of(drift["changes"])
    assert receipts.policy_drift(signed, signed) == {"changes": [], "drift_sha256": receipts.digest_of([])}


@pytest.mark.parametrize("signed, current", [
    ({"a": 1}, {"a": 1, "b": 2}),
    ({"a": 1, "b": 2}, {"a": 1}),
    ({"a": 1}, {"a": [1]}),
    ({"a": ["x"]}, {"a": 1}),
    ({"a": ["b", "a"]}, {"a": ["a", "b"]}),
    ({"a": ["a", "a"]}, {"a": ["a"]}),
    ({"a": True}, {"a": True}),
    ({"a": -1}, {"a": 1}),
    ({"A key": 1}, {"A key": 1}),
    ([], {}),
])
def test_policy_drift_refuses(signed, current):
    with pytest.raises(ValueError):
        receipts.policy_drift(signed, current)


# --------------------------------------------------------------------------------------------------
# amendment receipt
# --------------------------------------------------------------------------------------------------

SIGNED_VALUES = {"bridge_reporting_list": ["a.py"], "retry_limit": 2}
CANDIDATE_VALUES = {"bridge_reporting_list": ["a.py", "b.py"], "retry_limit": 2}
DRIFT = receipts.policy_drift(SIGNED_VALUES, CANDIDATE_VALUES)["drift_sha256"]


def run_record(index: int, reg: dict, **changes: object) -> dict:
    record = {"run_index": index, "run_sha256": sha(f"run {index}"), "registration_sha256": reg["registration_sha256"],
              "harness_sha256": reg["harness_sha256"], "state": "completed", "issuer": "ci-app:measurement-workflow",
              "source": f"https://example.invalid/runs/{index}", "source_sha256": sha(f"run record {index}"),
              "data_start_utc": "2026-01-11T00:00:00Z", "data_end_utc": "2026-01-25T00:00:00Z"}
    record.update(changes)
    return record


def result_record(**changes: object) -> dict:
    record = {"exposure": 20, "baseline_numerator": 12, "baseline_denominator": 20, "candidate_numerator": 15,
              "candidate_denominator": 20, "failures": 1, "refusals": 1, "timeouts": 0, "missing": 1, "rollbacks": 0,
              "guards": [{"guard": guard, "failures": 0} for guard in receipts.GUARDS],
              "planted_cases": 6, "planted_baseline_caught": 6, "planted_candidate_admitted": 0,
              "harms": [{"harm": harm, "moved_wrong": False} for harm in HARMS]}
    record.update(changes)
    return record


def confirmation(provider: str, subject: str, **changes: object) -> dict:
    entry = {"identity": "confirm-" + provider, "provider": provider, "outcome": "pass", "subject_sha256": subject,
             "row_sha256": sha("confirmation row " + provider),
             "request_sha256": sha("confirmation request " + provider),
             "response_sha256": sha("confirmation response " + provider),
             "run": "https://example.invalid/runs/9/" + provider, "signer_commit": SIGNER}
    entry.update(changes)
    return entry


def amendment(kind: str = "large_step", reg: dict | None = None, change=None, confirm=None, **changes: object) -> dict:
    """A sealed amendment receipt. A large step is a confirmed one unless `changes` say otherwise.

    `change` edits the fields before the confirmations are made over them; `confirm(rows, subject)` edits the
    confirmations.
    """
    fields = {"schema": receipts.AMENDMENT_RECEIPT_SCHEMA, "kind": kind, "parent_policy_sha256": sha("policy"),
              "candidate_policy_sha256": sha("candidate"), "envelope_sha256": sha("envelope"),
              "signed_policy_sha256": sha("signed policy"), "drift_sha256": DRIFT,
              "release_receipt_sha256": sha("release receipt"), "registration": None, "runs": [], "result": None,
              "confirmations": [], "trial_phase": "", "created_utc": "2026-01-25T06:00:00Z"}
    if kind == "large_step":
        reg = reg or amendment_registration()
        fields.update(registration=reg, runs=[run_record(1, reg, state="aborted"), run_record(2, reg)],
                      result=result_record(), trial_phase="confirmed")
    fields.update(changes)
    if change is not None:
        change(fields)
    if kind == "large_step" and fields["trial_phase"] == "confirmed" and "confirmations" not in changes:
        subject = receipts.confirmation_subject(fields)
        fields["confirmations"] = [confirmation(provider, subject) for provider in ("alpha", "beta", "gamma")]
        if confirm is not None:
            confirm(fields["confirmations"], subject)
    return receipts.sealed(fields, "receipt_sha256")


def trial_start(**changes: object) -> dict:
    return amendment(trial_phase="trial", runs=[], result=None, **changes)


def amendment_facts(record: dict, **changes: object) -> dict:
    digests = [run["source_sha256"] for run in record["runs"]]
    digests += [entry["row_sha256"] for entry in record["confirmations"]]
    values = {"stage": "confirm" if record["kind"] == "large_step" else "apply",
              "effective_policy_sha256": sha("policy"), "envelope_sha256": sha("envelope"),
              "signed_policy_sha256": sha("signed policy"), "release_receipt_sha256": sha("release receipt"),
              "expected_drift_sha256": DRIFT, "envelope_measures": MEASURES, "envelope_harms": HARMS,
              "source_digests": digests, "now_utc": "2026-01-25T12:00:00Z"}
    values.update(changes)
    return values


def amendment_refusals(record: dict, **changes: object) -> list[str]:
    return receipts.amendment_refusals(record, **amendment_facts(record, **changes))


@pytest.mark.parametrize("kind", ["tightening", "small_step", "large_step"])
def test_amendment_receipt_is_valid(kind):
    record = amendment(kind)
    assert receipts.amendment_problems(record, envelope_measures=MEASURES) == []
    assert amendment_refusals(record) == []


def test_build_amendment_receipt():
    record = amendment("small_step")
    fields = {key: record[key] for key in ("kind", "parent_policy_sha256", "candidate_policy_sha256",
                                           "envelope_sha256", "signed_policy_sha256", "drift_sha256",
                                           "release_receipt_sha256", "created_utc")}
    assert receipts.build_amendment_receipt(envelope_measures=MEASURES, **fields) == record
    with pytest.raises(ValueError, match="only a large step"):
        receipts.build_amendment_receipt(envelope_measures=MEASURES, trial_phase="trial", **fields)


@pytest.mark.parametrize("changes, text", [
    ({"effective_policy_sha256": sha("a newer policy")}, "not the policy in force"),
    ({"envelope_sha256": sha("another envelope")}, "another envelope"),
    ({"signed_policy_sha256": sha("another signed policy")}, "another signed policy"),
    ({"release_receipt_sha256": sha("another release")}, "not bound to the release receipt"),
    ({"expected_drift_sha256": receipts.digest_of([])}, "drift digest is not the difference"),
    ({"now_utc": "yesterday"}, "caller's facts are not usable"),
    ({"stage": "merge"}, "caller's facts are not usable"),
    ({"envelope_harms": "none"}, "caller's facts are not usable"),
    ({"source_digests": None}, "caller's facts are not usable"),
    ({"effective_policy_sha256": "current"}, "caller's facts are not usable"),
])
@pytest.mark.parametrize("kind", ["tightening", "small_step", "large_step"])
def test_amendment_refused_on_binding(kind, changes, text):
    problems = amendment_refusals(amendment(kind), **changes)
    assert says(problems, text), problems


def test_the_stage_must_fit_the_kind():
    assert says(amendment_refusals(amendment("small_step"), stage="trial"), "does not fit a small_step")
    assert says(amendment_refusals(amendment("tightening"), stage="confirm"), "does not fit a tightening")
    assert says(amendment_refusals(amendment(), stage="apply"), "does not fit a large_step")


@pytest.mark.parametrize("changes", [
    {"registration": amendment_registration()},
    {"runs": [run_record(1, amendment_registration())]},
    {"result": result_record()},
    {"confirmations": [confirmation("alpha", sha("subject"))]},
    {"trial_phase": "confirmed"},
])
def test_a_small_step_carries_no_measurement(changes):
    record = amendment("small_step", **changes)
    assert says(receipts.amendment_problems(record, envelope_measures=MEASURES), "only a large step")


def test_the_candidate_must_differ_from_the_parent():
    record = amendment("tightening", candidate_policy_sha256=sha("policy"))
    assert says(receipts.amendment_problems(record, envelope_measures=MEASURES), "candidate policy is the parent")


def test_a_trial_starts_from_its_registration_alone():
    record = trial_start()
    assert receipts.amendment_problems(record, envelope_measures=MEASURES) == []
    at_start = {"stage": "trial", "now_utc": "2026-01-10T13:00:00Z"}
    assert amendment_refusals(record, **at_start) == []
    assert says(amendment_refusals(record, stage="trial", now_utc="2026-01-10T11:00:00Z"), "dated after the caller")
    assert says(amendment_refusals(record, stage="trial", now_utc="2026-01-26T00:00:01Z"), "deadline has passed")
    assert says(amendment_refusals(record, now_utc="2026-01-25T12:00:00Z"), "recorded as trial, not as confirmed")
    assert says(amendment_refusals(amendment(), **at_start), "records the phase confirmed, not the start of a trial")
    measured = amendment(trial_phase="trial", confirmations=[])
    assert says(amendment_refusals(measured, **at_start), "a trial starts before any outcome is collected")


def runs(*records):
    def change(fields):
        fields["runs"] = [run_record(index, fields["registration"], **values) for index, values in records]
    return change


def result(**values: object):
    def change(fields):
        fields["result"] = result_record(**values)
    return change


def no_result(fields):
    fields["result"] = None


def guard_result(guard: str, failures: int):
    return result(guards=[{"guard": name, "failures": failures if name == guard else 0} for name in receipts.GUARDS])


@pytest.mark.parametrize("change, text", [
    (runs((1, {"registration_sha256": sha("a later declaration")})), "made under another registration"),
    (runs((1, {"harness_sha256": sha("another harness")})), "another harness than the registered one"),
    (runs((2, {})), "not numbered 1, 2, 3"),
    (runs((1, {}), (3, {})), "not numbered 1, 2, 3"),
    (runs((1, {"state": "aborted"}), (2, {"state": "failed"})), "no measurement run completed"),
    (runs(), "no measurement run completed"),
    (runs((1, {"data_start_utc": "2026-01-10T00:00:00Z"})), "outside the registered observation window"),
    (runs((1, {"data_end_utc": "2026-01-25T00:00:01Z"})), "outside the registered observation window"),
    (runs((1, {"data_start_utc": "2026-01-20T00:00:00Z", "data_end_utc": "2026-01-19T00:00:00Z"})),
     "outside the registered observation window"),
    (no_result, "holds no result"),
    (result(exposure=19), "exposure is not the candidate denominator"),
    (result(exposure=4, candidate_denominator=4, candidate_numerator=3, failures=0, refusals=0, missing=0),
     "below the registered minimum"),
    (result(failures=4), "are not in the denominator"),
    (result(candidate_numerator=12), "below the registered threshold"),
    (result(candidate_numerator=12, baseline_numerator=12), "below the registered threshold"),
    (guard_result("rollback_succeeds", 1), "guard rollback_succeeds is outside its tolerance"),
    (result(guards=[{"guard": guard, "failures": 0} for guard in receipts.GUARDS[1:]]), "every registered guard"),
    (result(guards=[{"guard": guard, "failures": 0} for guard in receipts.GUARDS + receipts.GUARDS[:1]]),
     "every registered guard"),
    (result(planted_candidate_admitted=1), "admitted a planted defect"),
    (result(planted_cases=0, planted_baseline_caught=0), "planted-defect counts are not usable"),
    (result(planted_baseline_caught=7), "planted-defect counts are not usable"),
    (result(harms=[{"harm": harm, "moved_wrong": harm == "release_reverted"} for harm in HARMS]),
     "harm release_reverted moved the wrong way"),
    (result(harms=[{"harm": harm, "moved_wrong": False} for harm in HARMS[1:]]), "every harm of the signed list"),
    (result(harms=[{"harm": harm, "moved_wrong": False} for harm in HARMS + HARMS[:1]]),
     "every harm of the signed list"),
])
def test_large_step_confirmation_refused_on_the_measurement(change, text):
    problems = amendment_refusals(amendment(change=change))
    assert says(problems, text), problems


@pytest.mark.parametrize("confirm, text", [
    (lambda rows, subject: rows[0].update(outcome="negative"), "confirm-alpha answered negative on the trial evidence"),
    (lambda rows, subject: rows[0].update(outcome="timeout"), "confirm-alpha does not have exactly one answer"),
    (lambda rows, subject: rows[0].update(outcome="invalid"), "confirm-alpha does not have exactly one answer"),
    (lambda rows, subject: rows.pop(), "confirm-gamma does not have exactly one answer"),
    (lambda rows, subject: rows.clear(), "confirm-beta does not have exactly one answer"),
    (lambda rows, subject: rows.append(confirmation("alpha", subject, row_sha256=sha("a second row"))),
     "confirm-alpha does not have exactly one answer"),
    (lambda rows, subject: rows[0].update(provider="gamma"), "not from a registered confirmer and its platform"),
    (lambda rows, subject: rows.append(confirmation("delta", subject)), "not from a registered confirmer"),
    (lambda rows, subject: rows[0].update(subject_sha256=sha("other evidence")), "over other evidence"),
    (lambda rows, subject: rows[1].update(row_sha256=rows[0]["row_sha256"]), "two confirmations cite the same row"),
    (lambda rows, subject: rows[0].update(signer_commit="main"), "confirmations[0] is not valid"),
])
def test_large_step_confirmation_refused_on_the_confirmations(confirm, text):
    problems = amendment_refusals(amendment(confirm=confirm))
    assert says(problems, text), problems


def test_a_confirmation_made_before_the_result_changed_does_not_count():
    record = amendment()
    stale = copy.deepcopy(record)
    stale["result"]["candidate_numerator"] = 20
    stale = receipts.sealed(stale, "receipt_sha256")
    assert says(amendment_refusals(stale), "over other evidence than this registration, runs and result")


def test_a_lower_is_better_measure_is_compared_the_other_way():
    reg = amendment_registration(measure="defects_per_release", direction="lower")
    better = amendment(reg=reg, change=result(baseline_numerator=6, candidate_numerator=4, failures=0, refusals=0,
                                              missing=0))
    assert amendment_refusals(better) == []
    worse = amendment(reg=reg, change=result(baseline_numerator=4, candidate_numerator=6, failures=0, refusals=0,
                                             missing=0))
    assert says(amendment_refusals(worse), "below the registered threshold")


def test_the_threshold_is_met_exactly_at_its_value():
    exact = amendment(change=result(baseline_numerator=12, candidate_numerator=13, failures=0, refusals=0, missing=0))
    assert amendment_refusals(exact) == []


def test_a_guard_inside_a_signed_tolerance_passes():
    tolerant = amendment_registration(guard_tolerances=[
        {"guard": guard, "max_failures": 1 if guard == "rollback_succeeds" else 0} for guard in receipts.GUARDS])
    assert amendment_refusals(amendment(reg=tolerant, change=guard_result("rollback_succeeds", 1))) == []


@pytest.mark.parametrize("phase", ["trial", "expired", "ended_early"])
def test_only_a_confirmed_trial_supports_confirmation(phase):
    problems = amendment_refusals(amendment(trial_phase=phase))
    assert problems == [f"the trial is recorded as {phase}, not as confirmed"]


def test_the_trial_clock():
    record = amendment()
    assert says(amendment_refusals(record, now_utc="2026-01-26T00:00:01Z"), "deadline has passed")
    assert says(amendment_refusals(record, now_utc="2026-01-24T23:59:59Z"), "observation window has not ended")
    assert amendment_refusals(record, now_utc="2026-01-26T00:00:00Z") == []


def test_every_run_record_and_confirmation_row_must_have_been_re_read():
    record = amendment()
    full = amendment_facts(record)["source_digests"]
    for digest in full:
        problems = amendment_refusals(record, source_digests=[item for item in full if item != digest])
        assert says(problems, "was not re-read for this decision"), digest
    assert says(amendment_refusals(record, source_digests=[]), "run 1 cites a source")
    assert says(amendment_refusals(record, source_digests=[]), "confirmation of confirm-gamma cites a row")


def test_a_registration_that_differs_from_the_receipt_is_refused():
    other = amendment_registration(candidate_policy_sha256=sha("another candidate"))
    problems = receipts.amendment_problems(amendment(reg=other), envelope_measures=MEASURES)
    assert says(problems, "another candidate_policy_sha256 than the receipt")


def test_an_amendment_receipt_refuses_an_edit_after_sealing():
    record = amendment()
    record["trial_phase"] = "trial"
    assert says(receipts.amendment_problems(record, envelope_measures=MEASURES), "receipt_sha256 does not match")


@pytest.mark.parametrize("key", ["kind", "drift_sha256", "registration", "runs", "result", "confirmations",
                                 "trial_phase", "receipt_sha256"])
def test_amendment_receipt_needs_every_key(key):
    record = amendment()
    del record[key]
    assert says(receipts.amendment_problems(record, envelope_measures=MEASURES), "wrong keys")


# --------------------------------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------------------------------


def write(path, value) -> str:
    path.write_text(json.dumps(value), encoding="utf-8")
    return str(path)


def test_command_line_checks_each_kind(tmp_path, capsys):
    record, confirmed = receipt(), amendment()
    cases = [
        (["registration", write(tmp_path / "reg.json", registration())], 0),
        (["registration", write(tmp_path / "bad.json", registration(author="reviewer-one"))], 1),
        (["receipt", write(tmp_path / "receipt.json", record)], 0),
        (["release", write(tmp_path / "release.json", record), "--facts",
          write(tmp_path / "facts.json", facts(record))], 0),
        (["release", str(tmp_path / "release.json"), "--facts",
          write(tmp_path / "stale.json", facts(record, actual_head=OLD_HEAD))], 1),
        (["amendment-registration", write(tmp_path / "areg.json", amendment_registration()), "--facts",
          write(tmp_path / "measures.json", {"envelope_measures": MEASURES})], 0),
        (["amendment", write(tmp_path / "amend.json", confirmed), "--facts", str(tmp_path / "measures.json")], 0),
        (["amendment-step", str(tmp_path / "amend.json"), "--facts",
          write(tmp_path / "afacts.json", amendment_facts(confirmed))], 0),
        (["amendment-step", str(tmp_path / "amend.json"), "--facts",
          write(tmp_path / "late.json", amendment_facts(confirmed, now_utc="2026-02-01T00:00:00Z"))], 1),
    ]
    for arguments, expected in cases:
        assert receipts.main(arguments) == expected, arguments
        printed = json.loads(capsys.readouterr().out)
        assert printed["ok"] is (expected == 0)


def test_command_line_reports_unusable_input(tmp_path, capsys):
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text('{"schema": "a", "schema": "b"}', encoding="utf-8")
    assert receipts.main(["registration", str(duplicate)]) == 2
    assert receipts.main(["registration", str(tmp_path / "missing.json")]) == 2
    assert receipts.main(["release", write(tmp_path / "r.json", receipt())]) == 2
    assert receipts.main(["release", str(tmp_path / "r.json"), "--facts", write(tmp_path / "list.json", [])]) == 2
    assert receipts.main(["amendment-step", str(tmp_path / "r.json"), "--facts",
                          write(tmp_path / "extra.json", {"unknown_fact": 1})]) == 2
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(printed) == 5 and all(entry["ok"] is False and "error" in entry for entry in printed)


def test_the_release_check_takes_the_earlier_receipts(tmp_path, capsys):
    first = earlier_receipt()
    middle = receipt(successor(first, [], head=MID_HEAD), change=wait)
    last = receipt(successor(middle, []))
    known = facts(last, first_registration_sha256=first["registration"]["registration_sha256"])
    arguments = ["release", write(tmp_path / "now.json", last), "--facts", write(tmp_path / "facts.json", known),
                 "--earlier", write(tmp_path / "middle.json", middle),
                 "--earlier", write(tmp_path / "first.json", first)]
    assert receipts.main(arguments) == 1
    assert "was not carried over from earlier receipt 2" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------------
# the module stays inactive and self-contained
# --------------------------------------------------------------------------------------------------


def test_a_record_file_is_read_one_byte_past_the_limit_and_no_further():
    asked = []

    class Handle:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            asked.append(size)
            assert size == receipts.MAX_RECORD_BYTES + 1, "the read is not bounded"
            return b" " * size

    class Source:
        def open(self, mode):
            asked.append(mode)
            return Handle()

    with pytest.raises(ValueError, match="larger than a record may be"):
        receipts._read_record(Source())
    assert asked == ["rb", receipts.MAX_RECORD_BYTES + 1]


def test_a_record_file_at_the_limit_is_read_and_one_byte_more_is_refused(tmp_path, monkeypatch, capsys):
    text = json.dumps(registration())
    assert len(text) == len(text.encode("utf-8"))
    monkeypatch.setattr(receipts, "MAX_RECORD_BYTES", len(text) + 8)
    at_limit, over = tmp_path / "at.json", tmp_path / "over.json"
    at_limit.write_bytes((text + " " * 8).encode("utf-8"))
    over.write_bytes((text + " " * 9).encode("utf-8"))
    assert receipts.main(["registration", str(at_limit)]) == 0
    assert receipts.main(["registration", str(over)]) == 2
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert printed[0] == {"ok": True, "problems": []}
    assert printed[1]["ok"] is False and "larger than a record may be" in printed[1]["error"]


def test_the_module_uses_the_standard_library_only_and_reaches_nothing():
    import ast
    from pathlib import Path
    source = Path(receipts.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "argparse", "datetime", "hashlib", "json", "pathlib", "re", "sys", "unicodedata"}
    for word in ("subprocess", "urllib", "socket", "http.client", "os.environ", "write_text", "write_bytes"):
        assert word not in source, word
    # the only file access is the one bounded, read-only read of a record file
    assert source.count("open(") == source.count('path.open("rb")') == 1
    assert "read_bytes" not in source and "read_text" not in source


def test_nothing_else_in_the_repository_calls_the_module():
    from pathlib import Path
    root = Path(receipts.__file__).resolve().parents[1]
    own = {"tools/rule15_receipts.py", "tests/tools/test_rule15_receipts.py"}
    users = []
    for folder in ("tools", "waggledance", "ops", ".github", ".agent-bridge"):
        for path in (root / folder).rglob("*"):
            if path.suffix in (".py", ".ps1", ".yml", ".yaml") and path.is_file():
                if "rule15_receipts" in path.read_text(encoding="utf-8", errors="replace"):
                    users.append(path.relative_to(root).as_posix())
    assert sorted(set(users) - own) == []
