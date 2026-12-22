"""Staging of the optional history owner grant (descriptor set v4); synthetic only.

Only the installer's own helper functions and its own main admission block are
loaded, through the probe of test_wd_mind_runtime_provisioning. No bundle is
installed, no Mind module is imported and no runtime or worker is started.

Contract under test:
* descriptor set v4 = v3 plus wd-mind-owner-history.json, the v1 grant whose
  descriptor_sha256 is the pin of wd-mind-history-prefix.json staged beside it;
* v1..v3 are unchanged: they never carry a grant and never accept a chain
  generation;
* v4 alone may name wd-history-chain-v1-<sealed_bytes>-<64 lower hex>, only
  with an offset at or after the sealed bytes, and only when the package holds
  the two exact chain modules (the legacy reader pin stays required);
* the grant is staged only with the matching operator policy approval;
* what is staged is exactly what the manual owner launcher accepts.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil

import pytest

import test_wd_mind_runtime_provisioning as prov

ROOT = prov.ROOT
HISTORY = prov.HISTORY
GRANT = "wd-mind-owner-history.json"
POLICY = "5" * 64
SEGMENT = "tools-bootstrap/tools/bridge_segment_chain.py"
SOURCE = "tools-bootstrap/tools/bridge_chain_source.py"
SEGMENT_SHA = "5b2acce3499685133b77e3c325ad307ccf1f6bd14f11ffca2014ab177e8e3928"
SOURCE_SHA = "fdc993bbb2422edcce2a23d11e6642e44a1a8bc4b3c6140caae9c647c011f8ae"
CHAIN = "wd-history-chain-v1-10-" + "c" * 64
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows installer contract")
shells = pytest.mark.parametrize("shell", [prov.POWERSHELL, shutil.which("pwsh")], ids=["windows-powershell", "pwsh"])


def _dump(document):
    return json.dumps(document, ensure_ascii=False).encode("utf-8")


def _documents(tmp_path, *, generation=None, grant=None):
    docs = prov._history_documents(tmp_path)
    if generation is not None:
        docs[HISTORY]["generation"] = generation
    docs[GRANT] = {"schema": "wd.mind-owner-history.v1", "identifier_policy_sha256": POLICY,
                   "descriptor_sha256": hashlib.sha256(_dump(docs[HISTORY])).hexdigest(),
                   "refresh": "same_generation_append_only"}
    for key, value in (grant or {}).items():
        if value is None:
            docs[GRANT].pop(key, None)
        else:
            docs[GRANT][key] = value
    return docs


def _modules(segment=SEGMENT_SHA, source=SOURCE_SHA):
    lines = []
    if segment is not None:
        lines.append(f"$hashes['{SEGMENT}']='{segment}'")
    if source is not None:
        lines.append(f"$hashes['{SOURCE}']='{source}'")
    return ";".join(lines + ["Assert-WdMindRuntimeHistoryModules -Set $set -SourceHashes $hashes"])


def _approval(policy=POLICY):
    value = "$null" if policy is None else f"([pscustomobject]@{{PolicyHash='{policy}'}})"
    return f"Assert-WdMindRuntimeOwnerGrantPolicy -Set $set -Approval {value}"


# --- accepted ------------------------------------------------------------------

@shells
def test_v4_stages_the_grant_exactly_as_the_launcher_expects(tmp_path, shell):
    if not shell:
        pytest.skip("PowerShell Core is unavailable")
    docs = _documents(tmp_path)
    path = prov._fixture(tmp_path, docs, version=4)
    run, result = prov._probe(tmp_path, path, main=True, shell=shell, history_hash=prov._reader_hash(),
                              mutate=_approval())
    assert run.returncode == 0, result
    for name in (HISTORY, GRANT):
        raw = (tmp_path / name).read_bytes()
        assert Path(result["paths"][name]).read_bytes() == raw
        assert result["manifest"]["files"][name] == hashlib.sha256(raw).hexdigest().upper()
    # The launcher compares the grant with the lower-cased manifest pin of the history.
    staged = json.loads(Path(result["paths"][GRANT]).read_bytes())
    assert staged["descriptor_sha256"] == result["manifest"]["files"][HISTORY].lower()
    assert set(staged) == {"schema", "identifier_policy_sha256", "descriptor_sha256", "refresh"}
    assert set(result["hashes"]) == {*docs, prov.HISTORY_CODE, "tools-bootstrap/tools/wd_mind_e5_worker.py"}


@shells
def test_v4_chain_generation_stages_with_both_exact_modules(tmp_path, shell):
    if not shell:
        pytest.skip("PowerShell Core is unavailable")
    path = prov._fixture(tmp_path, _documents(tmp_path, generation=CHAIN), version=4)
    run, result = prov._probe(tmp_path, path, shell=shell, mutate=_modules(SEGMENT_SHA.upper(), SOURCE_SHA) + ";" + _approval())
    assert run.returncode == 0, result
    assert json.loads(Path(result["paths"][HISTORY]).read_bytes())["generation"] == CHAIN
    assert GRANT in result["paths"]


def test_v4_legacy_generation_needs_no_chain_module(tmp_path):
    path = prov._fixture(tmp_path, _documents(tmp_path), version=4)
    run, result = prov._probe(tmp_path, path, mutate=_modules(None, None))
    assert run.returncode == 0, result


@pytest.mark.parametrize("version", [1, 2, 3])
def test_older_sets_never_gain_a_grant_requirement(tmp_path, version):
    docs = prov._documents() if version == 1 else (
        prov._location_documents(tmp_path) if version == 2 else prov._history_documents(tmp_path))
    path = prov._fixture(tmp_path, docs, version=version)
    run, result = prov._probe(tmp_path, path, mutate=_modules(None, None) + ";" + _approval(None))
    assert run.returncode == 0, result
    assert GRANT not in result["paths"]


# --- refused before anything is staged -----------------------------------------

def _refused(tmp_path, docs, *, version=4, raw=None, mutate="", main=False, reason=None, after=None):
    path = prov._fixture(tmp_path, docs, raw=raw, version=version)
    if after:
        after()
    run, result = prov._probe(tmp_path, path, main=main, mutate=mutate,
                              history_hash=prov._reader_hash() if main else None)
    assert run.returncode == 23 and not result["stage_exists"], result
    assert "Mind " in result["reason"], result
    if reason:
        assert reason in result["reason"], result
    return result


@pytest.mark.parametrize("version", [1, 2, 3])
def test_older_sets_refuse_a_grant(tmp_path, version):
    _refused(tmp_path, _documents(tmp_path), version=version, reason="field set differs")


def test_v3_refuses_a_chain_generation(tmp_path):
    _refused(tmp_path, _v3_chain(tmp_path), version=3, reason="Mind history generation differs")


def _v3_chain(tmp_path):
    docs = prov._history_documents(tmp_path)
    docs[HISTORY]["generation"] = CHAIN
    return docs


def test_v4_without_the_grant_is_refused(tmp_path):
    _refused(tmp_path, prov._history_documents(tmp_path), reason="field set differs")


@pytest.mark.parametrize("generation", [
    "wd-history-chain-v1-0-" + "c" * 64, "wd-history-chain-v1-671088641-" + "c" * 64,
    "wd-history-chain-v1-10-" + "C" * 64, "wd-history-chain-v1-10-" + "c" * 63,
    "wd-history-chain-v2-10-" + "c" * 64, "wd-history-chain-v1-9-10-" + "c" * 64,
    "wd-history-chain-v1-010-" + "c" * 64, "wd-history-chain-v1-10-" + "c" * 64 + "\n",
], ids=["zero", "too_large", "upper", "short", "v2", "three_part", "leading_zero", "newline"])
def test_v4_refuses_any_other_chain_token(tmp_path, generation):
    _refused(tmp_path, _documents(tmp_path, generation=generation), mutate=_modules())


@pytest.mark.parametrize(("offset", "accepted"), [(1, False), (9, False), (10, True), (11, True)])
def test_v4_chain_offset_is_never_inside_the_sealed_bytes(tmp_path, offset, accepted):
    docs = prov._history_documents(tmp_path)
    docs[HISTORY].update(generation=CHAIN, offset=offset)
    docs[GRANT] = {"schema": "wd.mind-owner-history.v1", "identifier_policy_sha256": POLICY,
                   "descriptor_sha256": hashlib.sha256(_dump(docs[HISTORY])).hexdigest(),
                   "refresh": "same_generation_append_only"}
    if accepted:
        path = prov._fixture(tmp_path, docs, version=4)
        run, result = prov._probe(tmp_path, path, mutate=_modules())
        assert run.returncode == 0, result
    else:
        _refused(tmp_path, docs, mutate=_modules(), reason="Mind history seal differs")


def test_v4_chain_generation_still_needs_the_legacy_reader_pin(tmp_path):
    # The installer's own block with no history reader in the package.
    path = prov._fixture(tmp_path, _documents(tmp_path, generation=CHAIN), version=4)
    run, result = prov._probe(tmp_path, path, main=True, history_hash=None)
    assert run.returncode == 23 and "history reader differs" in result["reason"], result


@pytest.mark.parametrize(("segment", "source"), [
    (None, SOURCE_SHA), (SEGMENT_SHA, None), (None, None), ("a" * 64, SOURCE_SHA), (SEGMENT_SHA, "a" * 64),
    (SOURCE_SHA, SEGMENT_SHA),
], ids=["no_segment", "no_source", "neither", "segment_differs", "source_differs", "swapped"])
def test_v4_chain_generation_refused_without_both_exact_modules(tmp_path, segment, source):
    _refused(tmp_path, _documents(tmp_path, generation=CHAIN), mutate=_modules(segment, source),
             reason="chain module differs")


def test_main_admission_checks_the_chain_modules_itself(tmp_path):
    # The installer's own block, with a package that holds neither module.
    _refused(tmp_path, _documents(tmp_path, generation=CHAIN), main=True, reason="chain module differs")


@pytest.mark.parametrize("grant", [
    {"descriptor_sha256": "9" * 64},                       # another history, same policy
    {"descriptor_sha256": "C" * 64},
    {"descriptor_sha256": ["c" * 64]},
    {"identifier_policy_sha256": "A" * 64},
    {"identifier_policy_sha256": "5" * 63},
    {"identifier_policy_sha256": 5},
    {"refresh": "any"},
    {"refresh": None},
    {"chain": "x"},
    {"schema": "wd.mind-owner-history.v2"},
], ids=["other_history", "upper_history", "typed_history", "upper_policy", "short_policy", "typed_policy",
        "refresh", "missing_key", "extra_key", "v2"])
def test_v4_refuses_a_grant_that_is_not_the_bound_v1_form(tmp_path, grant):
    _refused(tmp_path, _documents(tmp_path, grant=grant))


@pytest.mark.parametrize("shape", ["array", "bom", "leading_space", "trailing_text", "too_large", "duplicate"])
def test_v4_refuses_a_grant_file_the_launcher_would_not_read(tmp_path, shape):
    docs = _documents(tmp_path)
    data = _dump(docs[GRANT])
    raw = {GRANT: {"array": b"[" + data + b"]", "bom": b"\xef\xbb\xbf" + data, "leading_space": b" " + data,
                   "trailing_text": data + b" ", "too_large": data + b"\n" * 4097,
                   "duplicate": b'{"refresh":"any",' + data[1:]}[shape]}
    _refused(tmp_path, docs, raw=raw)


def test_v4_grant_with_a_trailing_line_end_is_accepted(tmp_path):
    docs = _documents(tmp_path)
    path = prov._fixture(tmp_path, docs, raw={GRANT: _dump(docs[GRANT]) + b"\r\n"}, version=4)
    run, result = prov._probe(tmp_path, path)
    assert run.returncode == 0, result


def test_v4_grant_is_bound_to_the_history_bytes_not_their_meaning(tmp_path):
    # Same history document, other bytes: the grant no longer names it.
    docs = _documents(tmp_path)
    _refused(tmp_path, docs, raw={HISTORY: _dump(docs[HISTORY]) + b"\n"}, reason="grant binding differs")


@pytest.mark.parametrize("policy", [None, "6" * 64, POLICY[:-1] + "6"],
                         ids=["no_approval", "other_policy", "near_policy"])
def test_v4_grant_needs_the_matching_operator_policy_approval(tmp_path, policy):
    _refused(tmp_path, _documents(tmp_path), mutate=_approval(policy), reason="matching operator policy approval")


def test_v4_grant_changed_after_validation_is_refused(tmp_path):
    _refused(tmp_path, _documents(tmp_path),
             mutate=f"[IO.File]::AppendAllText({prov._quote(tmp_path / GRANT)}, \"`n\")")


def test_v4_grant_name_already_in_the_source_is_refused(tmp_path):
    _refused(tmp_path, _documents(tmp_path), mutate=f"$hashes['{GRANT}']='existing'")


# --- the installer text itself -------------------------------------------------

def _deploy():
    return prov.DEPLOY.read_text(encoding="utf-8-sig")


def test_main_body_runs_both_new_checks_once():
    text = _deploy()
    assert text.count("Assert-WdMindRuntimeHistoryModules -Set $mindRuntimeDescriptors -SourceHashes $sourceHashes") == 1
    assert text.count("Assert-WdMindRuntimeOwnerGrantPolicy -Set $mindRuntimeDescriptors -Approval $mindPolicyApproval") == 1
    # The policy comparison comes after the approval is built and before anything is staged.
    assert (text.index("$mindPolicyApproval = New-WdMindPolicyApprovalDescriptor")
            < text.index("Assert-WdMindRuntimeOwnerGrantPolicy -Set $mindRuntimeDescriptors")
            < text.index("Add-WdMindRuntimeDescriptorFiles -Set $mindRuntimeDescriptors"))


def test_package_records_name_both_chain_modules_once():
    definition = json.loads((ROOT / "ops/windows/reboot/bridge-code-files.json").read_text(encoding="utf-8"))
    for path, dotted in (("tools/bridge_segment_chain.py", "tools.bridge_segment_chain"),
                         ("tools/bridge_chain_source.py", "tools.bridge_chain_source")):
        assert definition["python_files"].count(path) == 1
        assert definition["import_smoke"]["package_modules"].count(dotted) == 1


@pytest.mark.parametrize(("path", "pin"), [
    ("tools/bridge_segment_chain.py", SEGMENT_SHA),
    ("tools/bridge_chain_source.py", SOURCE_SHA),
])
def test_pinned_module_digests_are_the_files_this_tree_ships(path, pin):
    # No skip and no other commit: the pin is the file in this checkout, as the
    # bundle archives it (Git blob bytes, so line ends are normalized to LF).
    assert _deploy().count("'" + pin + "'") == 1
    data = (ROOT / path).read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(data).hexdigest() == pin


# --- deliberate faults: each must change a result checked above -----------------

FAULTS = {
    "history_binding_dropped": (" -or\n        $Value.descriptor_sha256 -cne $HistoryHash) {", ") {"),
    "module_pin_unchecked": (" -or\n            $SourceHashes[$pair[0]] -ine $pair[1]) {", ") {"),
    "chain_offset_unchecked": (" -or $Value.offset -lt $chainSealed) {", ") {"),
    "chain_in_every_version": ("-AllowChain:$withOwnerGrant)", "-AllowChain)"),
    "policy_unchecked": (" -or $Approval.PolicyHash -cne $policy.Value) {", ") {"),
    "grant_shape_unchecked": ("if ($end -lt 2 -or $bytes[0] -ne 0x7b -or $bytes[$end - 1] -ne 0x7d) {", "if ($false) {"),
}


def _faulty(tmp_path, monkeypatch, name):
    old, new = FAULTS[name]
    text = _deploy().replace("\r\n", "\n")
    assert text.count(old) == 1, name
    path = tmp_path / "Deploy-Faulty.ps1"
    path.write_text(text.replace(old, new), encoding="utf-8")
    monkeypatch.setattr(prov, "DEPLOY", path)


def test_fault_history_binding_dropped(tmp_path, monkeypatch):
    _faulty(tmp_path, monkeypatch, "history_binding_dropped")
    path = prov._fixture(tmp_path, _documents(tmp_path, grant={"descriptor_sha256": "9" * 64}), version=4)
    assert prov._probe(tmp_path, path)[0].returncode == 0


def test_fault_module_pin_unchecked(tmp_path, monkeypatch):
    _faulty(tmp_path, monkeypatch, "module_pin_unchecked")
    path = prov._fixture(tmp_path, _documents(tmp_path, generation=CHAIN), version=4)
    assert prov._probe(tmp_path, path, mutate=_modules("a" * 64, SOURCE_SHA))[0].returncode == 0


def test_fault_chain_offset_unchecked(tmp_path, monkeypatch):
    _faulty(tmp_path, monkeypatch, "chain_offset_unchecked")
    docs = prov._history_documents(tmp_path)
    docs[HISTORY].update(generation=CHAIN, offset=9)
    docs[GRANT] = {"schema": "wd.mind-owner-history.v1", "identifier_policy_sha256": POLICY,
                   "descriptor_sha256": hashlib.sha256(_dump(docs[HISTORY])).hexdigest(),
                   "refresh": "same_generation_append_only"}
    path = prov._fixture(tmp_path, docs, version=4)
    assert prov._probe(tmp_path, path, mutate=_modules())[0].returncode == 0


def test_fault_chain_in_every_version(tmp_path, monkeypatch):
    _faulty(tmp_path, monkeypatch, "chain_in_every_version")
    path = prov._fixture(tmp_path, _v3_chain(tmp_path), version=3)
    assert prov._probe(tmp_path, path)[0].returncode == 0


def test_fault_policy_unchecked(tmp_path, monkeypatch):
    _faulty(tmp_path, monkeypatch, "policy_unchecked")
    path = prov._fixture(tmp_path, _documents(tmp_path), version=4)
    assert prov._probe(tmp_path, path, mutate=_approval("6" * 64))[0].returncode == 0


def test_fault_grant_shape_unchecked(tmp_path, monkeypatch):
    _faulty(tmp_path, monkeypatch, "grant_shape_unchecked")
    docs = _documents(tmp_path)
    path = prov._fixture(tmp_path, docs, raw={GRANT: _dump(docs[GRANT]) + b" "}, version=4)
    assert prov._probe(tmp_path, path)[0].returncode == 0
