# SPDX-License-Identifier: BUSL-1.1
"""Sealed owner on a synthetic offline bundle from this checkout.

The rolling owner must succeed. This file does not skip when a module is
missing, and it does not read another git commit.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "tools"))

from tools import bridge_chain_source as chain_source  # noqa: E402
from tools import bridge_segment_chain as chain  # noqa: E402
from tools import wd_mind_content_query_readonly as reader  # noqa: E402
from waggledance.core import bridge_log_reader as bridge  # noqa: E402

import test_wd_mind_full_runtime as suite  # noqa: E402

POLICY = b'{"identifiers":[],"schema":"wd.mind-identifier-policy.v2"}'
_CHILD = r"""
import hashlib, json, os, sys
sys.path.insert(0, sys.argv[1] + "/tools-bootstrap")
from tools import wd_mind_full_runtime as runtime
from waggledance.core import bridge_log_reader as bridge
request = json.loads(os.environ["SEALED_OWNER_REQUEST"])
policy = b'{"identifiers":[],"schema":"wd.mind-identifier-policy.v2"}'
pin = hashlib.sha256(policy).hexdigest()
report = {"has_chain_dependency": True, "has_chain_pins": True}
try:
    kwargs = {}
    if request.get("previous"):
        previous = request["previous"]
        kwargs["previous"] = (
            bridge.BridgeCursor(previous["offset"], previous["identity"], previous["generation"]),
            previous["digest"],
        )
    binding = runtime._assemble_history_owner(sys.argv[1], sys.argv[2], policy, pin, **kwargs)
    snap = binding.snapshot_for_query()
    cursor = snap["messages"]["end_cursor"]
    report.update(result="ok", private=type(binding) is runtime._PrivateBinding,
        kind=type(binding).__name__, offset=cursor.offset,
        identity=cursor.file_identity, generation=cursor.generation)
    query = runtime.assemble_full_runtime(enabled=True, bundle_root=sys.argv[1],
        expected_manifest_sha256=sys.argv[2], identifier_policy_bytes=policy,
        expected_identifier_policy_sha256=pin,
        history_cursor=bridge.BridgeCursor(request["offset"], request["identity"], request["generation"]),
        expected_history_prefix_sha256=request["digest"])
    report["query_private"] = type(query) is runtime._PrivateBinding
    report["query_kind"] = type(query).__name__
except runtime.FullRuntimeRefused:
    report.update(result="refused", kind="FullRuntimeRefused")
print(json.dumps(report))
"""


def _fixture(tmp_path: Path):
    wrapped = getattr(suite.synthetic_bundle, "__pytest_wrapped__", None)
    function = wrapped.obj if wrapped is not None else suite.synthetic_bundle.__wrapped__
    return function(tmp_path)


def _pin_file(bundle: Path, manifest: dict, relative: str, expected: str) -> None:
    body = (ROOT / relative).read_bytes().replace(b"\r\n", b"\n")
    digest = hashlib.sha256(body).hexdigest()
    if digest != expected:
        raise AssertionError("checkout bytes do not match the reader pin for " + relative)
    target = "tools-bootstrap/" + relative
    path = bundle / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    manifest["files"][target] = digest


def _rolling(tmp_path: Path) -> dict:
    case = _fixture(tmp_path)
    bundle = case["bundle"]
    source = case["source"]
    original = source.read_bytes()
    segments = original.splitlines(keepends=True)[:2]
    document = chain.build_manifest(segments)
    cut = document["total_bytes"]
    generation = chain_source.make_chain_generation_token(cut, document["head"])
    archive = source.parent / "archive"
    archive.mkdir()
    for part in segments:
        (archive / (hashlib.sha256(part).hexdigest() + ".jsonl")).write_bytes(part)
    source.with_name("events.chain.json").write_bytes(chain.dump_manifest(document))
    source.write_bytes(original[cut:])
    with bridge._open_log(source) as stream:
        identity = bridge._file_identity(stream)
    manifest_path = bundle / "deployment-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    for relative, expected in reader._CHAIN_PINS.items():
        _pin_file(bundle, manifest, relative, expected)
    history_body = (ROOT / reader._HISTORY_CODE).read_bytes().replace(b"\r\n", b"\n")
    _pin_file(bundle, manifest, reader._HISTORY_CODE, reader._HISTORY_SHA256)
    history = suite.canonical({
        "schema": "wd.mind-history-prefix.v1",
        "offset": len(original),
        "file_identity": identity,
        "generation": generation,
        "prefix_sha256": hashlib.sha256(original).hexdigest(),
    })
    grant = suite.canonical({
        "schema": "wd.mind-owner-history.v1",
        "refresh": "same_generation_append_only",
        "identifier_policy_sha256": hashlib.sha256(POLICY).hexdigest(),
        "descriptor_sha256": hashlib.sha256(history).hexdigest(),
    })
    for name, body in (
        ("wd-mind-history-prefix.json", history),
        ("wd-mind-owner-history.json", grant),
    ):
        (bundle / name).write_bytes(body)
        manifest["files"][name] = hashlib.sha256(body).hexdigest()
    raw = suite.canonical(manifest)
    manifest_path.write_bytes(raw)
    return {
        "bundle": bundle,
        "source": source,
        "archive": archive,
        "digest": hashlib.sha256(raw).hexdigest(),
        "offset": len(original),
        "identity": identity,
        "generation": generation,
        "prefix": hashlib.sha256(original).hexdigest(),
        "document": document,
    }


def _child_env(tmp_path: Path) -> dict:
    env = os.environ.copy()
    for name in list(env):
        if name.startswith(("AGENT_BRIDGE_", "WD_", "CLAUDE_", "GEMINI_", "ANTHROPIC_", "OPENAI_", "GOOGLE_")):
            del env[name]
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TEMP"] = str(tmp_path)
    env["TMP"] = str(tmp_path)
    return env


def _owner(tmp_path: Path, stage: dict, *, previous: dict | None = None) -> dict:
    request = {
        "offset": stage["offset"],
        "identity": stage["identity"],
        "generation": stage["generation"],
        "digest": stage["prefix"],
        "previous": previous,
    }
    env = _child_env(tmp_path)
    env["SEALED_OWNER_REQUEST"] = json.dumps(request)
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-", str(stage["bundle"]), stage["digest"]],
        input=_CHILD,
        check=False,
        capture_output=True,
        cwd=stage["bundle"],
        env=env,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_rolling_owner_succeeds_and_a_query_binding_cannot_own(tmp_path):
    stage = _rolling(tmp_path)
    report = _owner(tmp_path, stage)
    assert report["result"] == "ok"
    assert report["private"] is True
    assert report["kind"] == "_PrivateBinding"
    assert report["offset"] == stage["offset"]
    assert report["query_private"] is False
    assert report["query_kind"] == "_HistoryQueryBinding"
    restarted = _owner(tmp_path, stage, previous={
        "offset": report["offset"],
        "identity": report["identity"],
        "generation": report["generation"],
        "digest": stage["prefix"],
    })
    assert restarted["result"] == "ok"
    assert restarted["private"] is True
    assert restarted["offset"] == report["offset"]


@pytest.mark.parametrize("unexpected", ["unlisted_segment", "mixed_generation"])
def test_rolling_owner_refuses_unexpected_history_entry(tmp_path, unexpected):
    stage = _rolling(tmp_path)
    assert _owner(tmp_path, stage)["private"] is True
    if unexpected == "unlisted_segment":
        data = b'{"extra":true}\n'
        path = stage["archive"] / (hashlib.sha256(data).hexdigest() + ".jsonl")
    else:
        path = stage["source"].with_name("events.generation.json")
        data = b'{"generation":"wd-history-v1-10-20-' + b"a" * 64 + b'"}\n'
    assert not path.exists()
    path.write_bytes(data)
    report = _owner(tmp_path, stage)
    assert report["result"] == "refused"
    assert report["kind"] == "FullRuntimeRefused"
    assert "private" not in report


def test_rolling_owner_refuses_a_one_byte_archive_change(tmp_path):
    stage = _rolling(tmp_path)
    assert _owner(tmp_path, stage)["private"] is True
    segment = next(stage["archive"].glob("*.jsonl"))
    original = segment.read_bytes()
    mutated = bytearray(original)
    mutated[0] ^= 0x01
    segment.write_bytes(bytes(mutated))
    refused = _owner(tmp_path, stage)
    assert refused["result"] == "refused"
    assert refused["kind"] == "FullRuntimeRefused"


def test_chain_bytes_not_time_decide_archive_recovery(tmp_path):
    first = b'{"row":1}\n'
    second = b'{"row":2}\n'
    document = chain.build_manifest([first, second])
    archive = tmp_path / "archive"
    archive.mkdir()
    active = tmp_path / "events.jsonl"
    active.write_bytes(b"")
    for entry in document["entries"]:
        (archive / (entry["sha256"] + ".jsonl")).write_bytes(
            first if entry["sha256"] == hashlib.sha256(first).hexdigest() else second
        )
    state = chain.classify_archive(document, archive, active)
    assert state.status == "consistent"
    part = archive / (hashlib.sha256(b"tail\n").hexdigest() + ".jsonl.part")
    part.write_bytes(b"tail\n")
    active.write_bytes(b"tail\nmore\n")
    os.utime(part, (1_000_000_000, 1_000_000_000))
    older = chain.classify_archive(document, archive, active)
    assert older.status == "recoverable"
    assert part.name in older.removable
    listed = archive / (document["entries"][1]["sha256"] + ".jsonl")
    mutated = bytearray(listed.read_bytes())
    mutated[0] ^= 0x01
    listed.write_bytes(bytes(mutated))
    with pytest.raises(chain.SegmentChainError):
        chain.read_verified_segment(document["entries"][1], listed)
    listed.unlink()
    assert chain.classify_archive(document, archive, active).status == "refuse"


def test_chain_generation_token_roundtrip():
    token = chain_source.make_chain_generation_token(12, "ab" * 32)
    assert chain_source.parse_chain_generation_token(token) == (12, "ab" * 32)
    with pytest.raises(chain_source.ChainSourceError):
        chain_source.make_chain_generation_token(12, "AB" * 32)


# --- cold owner restart after one more valid seal (synthetic only) ---------


def _identity(source: Path) -> str:
    with bridge._open_log(source) as stream:
        return bridge._file_identity(stream)


def _previous(stage: dict, report: dict) -> dict:
    return {
        "offset": report["offset"],
        "identity": report["identity"],
        "generation": report["generation"],
        "digest": stage["prefix"],
    }


def _seal_one_more(stage: dict, *, replace_active: bool) -> dict:
    """Move the first active row into a new last segment. Logical history is unchanged."""
    source = stage["source"]
    rows = source.read_bytes().splitlines(keepends=True)
    assert len(rows) >= 2, "the fixture needs a row to seal and a row to keep"
    old = stage["document"]
    segments = [
        (stage["archive"] / (entry["sha256"] + ".jsonl")).read_bytes()
        for entry in old["entries"]
    ] + [rows[0]]
    document = chain.build_manifest(segments)
    # A valid seal keeps the previously pinned head as an earlier entry.
    assert chain.locate_pin(document, old["head"]) == len(old["entries"]) - 1
    assert document["head"] != old["head"]
    (stage["archive"] / (hashlib.sha256(rows[0]).hexdigest() + ".jsonl")).write_bytes(rows[0])
    source.with_name("events.chain.json").write_bytes(chain.dump_manifest(document))
    rest = b"".join(rows[1:])
    if replace_active:
        fresh = source.with_name("events.jsonl.next")
        fresh.write_bytes(rest)
        os.replace(fresh, source)
    else:
        source.write_bytes(rest)
    return {
        "document": document,
        "identity": _identity(source),
        "generation": chain_source.make_chain_generation_token(
            document["total_bytes"], document["head"]
        ),
    }


def _restage(stage: dict, sealed: dict, *, fresh_grant: bool) -> dict:
    """Stage the history descriptor for the new head, with or without a new grant."""
    bundle = stage["bundle"]
    manifest_path = bundle / "deployment-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    history = suite.canonical({
        "schema": "wd.mind-history-prefix.v1",
        "offset": stage["offset"],
        "file_identity": sealed["identity"],
        "generation": sealed["generation"],
        "prefix_sha256": stage["prefix"],
    })
    staged = [("wd-mind-history-prefix.json", history)]
    if fresh_grant:
        staged.append(("wd-mind-owner-history.json", suite.canonical({
            "schema": "wd.mind-owner-history.v1",
            "refresh": "same_generation_append_only",
            "identifier_policy_sha256": hashlib.sha256(POLICY).hexdigest(),
            "descriptor_sha256": hashlib.sha256(history).hexdigest(),
        })))
    for name, body in staged:
        (bundle / name).write_bytes(body)
        manifest["files"][name] = hashlib.sha256(body).hexdigest()
    raw = suite.canonical(manifest)
    manifest_path.write_bytes(raw)
    return dict(
        stage,
        digest=hashlib.sha256(raw).hexdigest(),
        identity=sealed["identity"],
        generation=sealed["generation"],
        document=sealed["document"],
    )


@pytest.mark.parametrize("append", [False, True], ids=["unchanged", "one-more-row"])
def test_same_head_cold_restart_keeps_the_grant(tmp_path, append):
    """No seal: the same package and grant start again, with or without a previous cursor."""
    stage = _rolling(tmp_path)
    first = _owner(tmp_path, stage)
    assert first["result"] == "ok" and first["private"] is True
    extra = b""
    if append:
        row = json.loads(stage["source"].read_bytes().splitlines()[-2])
        row["message"] = "ordinary synthetic work outcome after the first start"
        extra = suite.canonical(row) + b"\n"
        with stage["source"].open("ab") as writer:
            writer.write(extra)
    cold = _owner(tmp_path, stage)
    assert cold["result"] == "ok" and cold["private"] is True
    assert cold["generation"] == stage["generation"]
    assert cold["identity"] == stage["identity"]
    assert cold["offset"] == stage["offset"] + len(extra)
    warm = _owner(tmp_path, stage, previous=_previous(stage, first))
    assert warm["result"] == "ok" and warm["offset"] == cold["offset"]


@pytest.mark.parametrize("replace_active", [False, True], ids=["in-place", "replaced"])
def test_one_more_seal_refuses_the_old_binding_until_a_fresh_grant_is_staged(
        tmp_path, replace_active):
    stage = _rolling(tmp_path)
    first = _owner(tmp_path, stage)
    assert first["result"] == "ok" and first["private"] is True

    sealed = _seal_one_more(stage, replace_active=replace_active)
    source = stage["source"]
    # The seal is valid for a pin of the new head ...
    chain_source.check_chain_source(
        source,
        pinned_chain_digest=sealed["document"]["head"],
        expected_active_file_identity=sealed["identity"],
        end_offset=stage["offset"],
    )
    # ... and the old cursor is refused for the reason this test is about.
    reason = ("file identity mismatch" if sealed["identity"] != stage["identity"]
              else "chain extended after cursor was bound")
    old_cursor = bridge.BridgeCursor(stage["offset"], stage["identity"], stage["generation"])
    with pytest.raises(chain_source.ChainSourceError, match=reason):
        with chain_source.open_chain_source(
                source, end_cursor=old_cursor, expected_prefix_sha256=stage["prefix"]):
            pytest.fail("the old cursor opened a chain that was sealed again")

    # 1. Stale binding: the untouched package, cold and with the old cursor.
    assert _owner(tmp_path, stage)["result"] == "refused"
    assert _owner(tmp_path, stage, previous=_previous(stage, first))["result"] == "refused"

    # 2. Stale grant: the history descriptor names the new head, the grant does not.
    half = _restage(stage, sealed, fresh_grant=False)
    assert half["digest"] != stage["digest"]
    assert _owner(tmp_path, half)["result"] == "refused"

    # 3. Fresh explicit grant for the new descriptor: a cold start binds the new head.
    fresh = _restage(stage, sealed, fresh_grant=True)
    rebound = _owner(tmp_path, fresh)
    assert rebound["result"] == "ok" and rebound["private"] is True
    assert rebound["kind"] == "_PrivateBinding"
    assert rebound["generation"] == sealed["generation"] != stage["generation"]
    assert rebound["identity"] == sealed["identity"]
    assert rebound["offset"] == stage["offset"]
    assert rebound["query_kind"] == "_HistoryQueryBinding"

    # 4. A cursor of the old head is never carried into the new one.
    assert _owner(tmp_path, fresh, previous=_previous(stage, first))["result"] == "refused"
    # 5. Same head again: the new cursor restarts under the same fresh grant.
    again = _owner(tmp_path, fresh, previous=_previous(fresh, rebound))
    assert again["result"] == "ok" and again["offset"] == rebound["offset"]
    # 6. The package digest of the old staging is gone for good.
    assert _owner(tmp_path, stage)["result"] == "refused"


# --- a second seal after a rebind: the owner lifecycle over three heads (synthetic only) ---


def _logical(stage: dict) -> bytes:
    """The whole logical history of a stage: its sealed segments in manifest order, then the active rows."""
    sealed = b"".join(
        (stage["archive"] / (entry["sha256"] + ".jsonl")).read_bytes()
        for entry in stage["document"]["entries"]
    )
    return sealed + stage["source"].read_bytes()


def _cursor(stage: dict, report: dict) -> dict:
    """A previous cursor for any reported offset, with the digest of exactly that much history.
    Take it before the next seal: afterwards the stage's manifest no longer describes the files."""
    return {
        "offset": report["offset"],
        "identity": report["identity"],
        "generation": report["generation"],
        "digest": hashlib.sha256(_logical(stage)[:report["offset"]]).hexdigest(),
    }


def _append_row(stage: dict, template: dict, note: str) -> bytes:
    row = dict(template, message=note)
    extra = suite.canonical(row) + b"\n"
    with stage["source"].open("ab") as writer:
        writer.write(extra)
    return extra


@pytest.mark.parametrize("modes", [(False, True), (True, False), (False, False)],
                         ids=["in-place-then-replaced", "replaced-then-in-place", "in-place-twice"])
def test_second_seal_needs_a_second_fresh_grant_and_keeps_the_logical_history(tmp_path, modes):
    stage = _rolling(tmp_path)
    pair_1 = {name: (stage["bundle"] / name).read_bytes()
              for name in ("wd-mind-history-prefix.json", "wd-mind-owner-history.json")}
    # The same row the same-head test appends, taken before any seal moves it.
    template = json.loads(stage["source"].read_bytes().splitlines()[-2])
    history = _logical(stage)
    first = _owner(tmp_path, stage)
    assert first["result"] == "ok" and first["private"] is True

    # Head 2: first seal, fresh grant, cold start.
    sealed_2 = _seal_one_more(stage, replace_active=modes[0])
    head_2 = _restage(stage, sealed_2, fresh_grant=True)
    assert _logical(head_2) == history
    bound_2 = _owner(tmp_path, head_2)
    assert bound_2["result"] == "ok" and bound_2["private"] is True
    assert bound_2["generation"] == sealed_2["generation"] and bound_2["offset"] == stage["offset"]

    # Ordinary work under head 2: one more complete row, picked up from the head 2 cursor.
    extra = _append_row(head_2, template, "ordinary synthetic work outcome between the two seals")
    grown = _owner(tmp_path, head_2, previous=_cursor(head_2, bound_2))
    assert grown["result"] == "ok" and grown["offset"] == stage["offset"] + len(extra)
    assert grown["generation"] == sealed_2["generation"]
    history += extra
    assert _logical(head_2) == history
    cursor_2 = _cursor(head_2, grown)

    # Head 3: second seal. Both earlier heads stay in the manifest as earlier entries, in order.
    sealed_3 = _seal_one_more(head_2, replace_active=modes[1])
    document = sealed_3["document"]
    assert chain.locate_pin(document, stage["document"]["head"]) == len(stage["document"]["entries"]) - 1
    assert chain.locate_pin(document, sealed_2["document"]["head"]) == len(sealed_2["document"]["entries"]) - 1
    assert len(document["entries"]) == len(stage["document"]["entries"]) + 2
    assert len({stage["generation"], sealed_2["generation"], sealed_3["generation"]}) == 3
    assert _logical(dict(head_2, document=document)) == history

    # 1. The head 2 binding is now as out of date as the head 1 binding: cold, and with its newest cursor.
    assert _owner(tmp_path, head_2)["result"] == "refused"
    assert _owner(tmp_path, head_2, previous=cursor_2)["result"] == "refused"
    assert _owner(tmp_path, stage)["result"] == "refused"
    # The line above is refused for its package digest alone: the manifest on disk is the
    # head 2 one. Put the head 1 descriptor and grant back. The manifest is then byte for byte
    # the first one, so digest, descriptor and grant all match each other again, and the only
    # thing out of date is the head they name.
    oldest = head_2
    for name, body in pair_1.items():
        oldest = _put(oldest, name, body)
    assert oldest["digest"] == stage["digest"] != head_2["digest"]
    if modes == (False, False):
        # Neither seal replaced the active file, so the identity the first descriptor names
        # is still the file's. What refuses this start is the head alone, two entries back.
        assert sealed_2["identity"] == sealed_3["identity"] == stage["identity"]
        assert chain.locate_pin(document, stage["document"]["head"]) == len(document["entries"]) - 3
    else:
        assert sealed_3["identity"] != stage["identity"]
    assert _owner(tmp_path, stage)["result"] == "refused"
    assert _owner(tmp_path, stage, previous=_previous(stage, first))["result"] == "refused"

    # 2. A second fresh grant binds head 3. The descriptor still names the original offset and
    #    prefix; the owner sees all of the history, the row from between the seals included.
    head_3 = _restage(head_2, sealed_3, fresh_grant=True)
    assert head_3["offset"] == stage["offset"] and head_3["prefix"] == stage["prefix"]
    assert len({stage["digest"], head_2["digest"], head_3["digest"]}) == 3
    bound_3 = _owner(tmp_path, head_3)
    assert bound_3["result"] == "ok" and bound_3["private"] is True
    assert bound_3["kind"] == "_PrivateBinding" and bound_3["query_kind"] == "_HistoryQueryBinding"
    assert bound_3["generation"] == sealed_3["generation"]
    assert bound_3["identity"] == sealed_3["identity"]
    assert bound_3["offset"] == len(history) == stage["offset"] + len(extra)

    # 3. No cursor of an earlier head is carried into head 3, however recent.
    assert _owner(tmp_path, head_3, previous=_previous(stage, first))["result"] == "refused"
    assert _owner(tmp_path, head_3, previous=cursor_2)["result"] == "refused"

    # 4. The head 3 cursor restarts under the same grant, and later work is picked up from it.
    cursor_3 = _cursor(head_3, bound_3)
    again = _owner(tmp_path, head_3, previous=cursor_3)
    assert again["result"] == "ok" and again["offset"] == bound_3["offset"]
    later = _append_row(head_3, template, "ordinary synthetic work outcome after the second rebind")
    after = _owner(tmp_path, head_3, previous=cursor_3)
    assert after["result"] == "ok" and after["offset"] == bound_3["offset"] + len(later)
    assert _logical(head_3) == history + later

    # 5. Neither earlier package digest comes back.
    assert _owner(tmp_path, stage)["result"] == "refused"
    assert _owner(tmp_path, head_2)["result"] == "refused"


# --- negative control: after the second seal only the grant for head 3 is accepted ---


def _put(stage: dict, name: str, body: bytes) -> dict:
    """Stage one pinned file with exactly these bytes and return the stage under its new digest."""
    bundle = stage["bundle"]
    manifest_path = bundle / "deployment-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    (bundle / name).write_bytes(body)
    manifest["files"][name] = hashlib.sha256(body).hexdigest()
    raw = suite.canonical(manifest)
    manifest_path.write_bytes(raw)
    return dict(stage, digest=hashlib.sha256(raw).hexdigest())


def test_after_the_second_seal_no_earlier_grant_or_descriptor_is_accepted(tmp_path):
    grant_name, descriptor_name = "wd-mind-owner-history.json", "wd-mind-history-prefix.json"
    stage = _rolling(tmp_path)
    grant_1 = (stage["bundle"] / grant_name).read_bytes()
    template = json.loads(stage["source"].read_bytes().splitlines()[-2])
    assert _owner(tmp_path, stage)["result"] == "ok"

    sealed_2 = _seal_one_more(stage, replace_active=False)
    head_2 = _restage(stage, sealed_2, fresh_grant=True)
    grant_2 = (stage["bundle"] / grant_name).read_bytes()
    descriptor_2 = (stage["bundle"] / descriptor_name).read_bytes()
    assert _owner(tmp_path, head_2)["result"] == "ok"
    _append_row(head_2, template, "ordinary synthetic work outcome between the two seals")

    sealed_3 = _seal_one_more(head_2, replace_active=True)
    assert len({grant_1, grant_2}) == 2

    # a. The descriptor names head 3, the grant is still the one issued for head 2.
    kept = _restage(head_2, sealed_3, fresh_grant=False)
    assert (stage["bundle"] / grant_name).read_bytes() == grant_2
    assert _owner(tmp_path, kept)["result"] == "refused"

    # b. The descriptor names head 3, the grant is the one issued for head 1.
    oldest = _put(kept, grant_name, grant_1)
    assert _owner(tmp_path, oldest)["result"] == "refused"

    # c. Control: the same files with the grant issued for this descriptor are accepted, so the
    #    two refusals above are about the grant and nothing else.
    head_3 = _restage(head_2, sealed_3, fresh_grant=True)
    grant_3 = (stage["bundle"] / grant_name).read_bytes()
    assert len({grant_1, grant_2, grant_3}) == 3
    accepted = _owner(tmp_path, head_3)
    assert accepted["result"] == "ok" and accepted["private"] is True
    assert accepted["generation"] == sealed_3["generation"]

    # d. The grant for head 3 with the descriptor of head 2 put back: refused as well.
    mixed = _put(head_3, descriptor_name, descriptor_2)
    assert _owner(tmp_path, mixed)["result"] == "refused"

    # e. Putting the head 3 descriptor back restores exactly the accepted package.
    restored = _restage(head_2, sealed_3, fresh_grant=True)
    assert restored["digest"] == head_3["digest"]
    assert _owner(tmp_path, restored)["result"] == "ok"


# --- P1: Private owner assembly with established repo historical CR vector ---


def _owner_only_child() -> str:
    """Isolate _assemble_history_owner from the later read-only query assembly in _CHILD."""
    head = _CHILD.split("    query = runtime.assemble_full_runtime", 1)[0]
    assert 'report.update(result="ok"' in head and "query = runtime" not in head
    return (
        head
        + 'except runtime.FullRuntimeRefused:\n'
        + '    report.update(result="refused", kind="FullRuntimeRefused")\n'
        + 'print(json.dumps(report))\n'
    )


def _owner_only(tmp_path: Path, stage: dict, *, previous: dict | None = None) -> dict:
    request = {
        "offset": stage["offset"],
        "identity": stage["identity"],
        "generation": stage["generation"],
        "digest": stage["prefix"],
        "previous": previous,
    }
    env = _child_env(tmp_path)
    env["SEALED_OWNER_REQUEST"] = json.dumps(request)
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-", str(stage["bundle"]), stage["digest"]],
        input=_owner_only_child(),
        check=False,
        capture_output=True,
        cwd=stage["bundle"],
        env=env,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _stage_historical_cr_owner(tmp_path: Path, layout: str, place: str, kind: str) -> dict:
    """Stage an offline split or chain owner bundle with ordinary or historical CR rows."""
    fixture = _fixture(tmp_path)
    bundle, active = fixture["bundle"], fixture["source"]
    baseline = json.loads(active.read_bytes().split(b"\n")[0])

    def _sha(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def _row(n: int) -> bytes:
        return suite.canonical(
            dict(
                baseline,
                message=f"ordinary synthetic message {n}",
                ts_utc=f"2026-01-01T00:0{n}:00.000000Z",
            )
        )

    if kind == "pair":
        import test_wd_mind_chain_query as chain_tests

        pair = chain_tests._historical_cr_line()
    else:
        separator = {"lf": b"\n", "crlf": b"\r\n", "broken": b"\r"}[kind]
        second = b"not-json" if kind == "broken" else _row(3)
        pair = _row(2) + separator + second + b"\r\n"

    before, after = _row(1) + b"\n", _row(4) + b"\n"
    if place == "archive":
        parts, tail = [before + pair + after, _row(5) + b"\n"], _row(6) + b"\n"
    elif place == "active":
        parts, tail = [before, _row(5) + b"\n"], pair + after + _row(6) + b"\n"
    elif place == "both":
        parts, tail = [before + pair + after, _row(5) + b"\n"], pair + after + _row(6) + b"\n"
    elif place == "active_interior":
        parts, tail = [before, _row(5) + b"\n"], _row(7) + b"\n" + pair + after + _row(6) + b"\n"
    else:
        raise ValueError("unexpected place: " + place)

    archive = active.parent / "archive"
    archive.mkdir()
    original = b"".join(parts) + tail
    active.write_bytes(tail)
    cut = len(original) - len(tail)
    document = None
    if layout == "chain":
        document = chain.build_manifest(parts)
        for part in parts:
            (archive / (_sha(part) + ".jsonl")).write_bytes(part)
        active.with_name("events.chain.json").write_bytes(chain.dump_manifest(document))
        generation = chain_source.make_chain_generation_token(cut, document["head"])
    elif layout == "split":
        (archive / (_sha(original) + ".jsonl")).write_bytes(b"".join(parts))
        generation = f"wd-history-v1-{cut}-{len(original)}-{_sha(original)}"
        active.with_name("events.generation.json").write_bytes(
            suite.canonical({"generation": generation})
        )
    else:
        raise ValueError("unexpected layout: " + layout)

    with bridge._open_log(active) as stream:
        identity = bridge._file_identity(stream)

    manifest_path = bundle / "deployment-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    if layout == "chain":
        for relative, expected in reader._CHAIN_PINS.items():
            _pin_file(bundle, manifest, relative, expected)
    _pin_file(bundle, manifest, reader._HISTORY_CODE, reader._HISTORY_SHA256)

    history = suite.canonical(
        {
            "schema": "wd.mind-history-prefix.v1",
            "offset": len(original),
            "file_identity": identity,
            "generation": generation,
            "prefix_sha256": _sha(original),
        }
    )
    grant = suite.canonical(
        {
            "schema": "wd.mind-owner-history.v1",
            "refresh": "same_generation_append_only",
            "identifier_policy_sha256": _sha(POLICY),
            "descriptor_sha256": _sha(history),
        }
    )
    for name, body in (
        ("wd-mind-history-prefix.json", history),
        ("wd-mind-owner-history.json", grant),
    ):
        (bundle / name).write_bytes(body)
        manifest["files"][name] = _sha(body)

    raw = suite.canonical(manifest)
    manifest_path.write_bytes(raw)
    return {
        "bundle": bundle,
        "source": active,
        "archive": archive,
        "document": document,
        "digest": _sha(raw),
        "offset": len(original),
        "identity": identity,
        "generation": generation,
        "prefix": _sha(original),
    }


@pytest.mark.parametrize("layout", ["split", "chain"])
@pytest.mark.parametrize("place", ["archive", "active"])
@pytest.mark.parametrize("kind", ["lf", "crlf", "pair", "broken"])
def test_historical_cr_private_owner_assembly(
    tmp_path: Path, layout: str, place: str, kind: str
) -> None:
    """Private owner assembly accepts ordinary LF/CRLF and the pinned repo CR vector, and refuses broken CR."""
    case = _stage_historical_cr_owner(tmp_path, layout, place, kind)
    result = _owner_only(tmp_path, case)
    if kind == "broken":
        assert result["result"] == "refused"
        assert result["kind"] == "FullRuntimeRefused"
        assert "private" not in result
    else:
        assert result["result"] == "ok"
        assert result["private"] is True
        assert result["kind"] == "_PrivateBinding"
        assert result["offset"] == case["offset"]
        assert result["identity"] == case["identity"]
        assert result["generation"] == case["generation"]


# --- B1: Duplicate pinned historical CR vector across archive and active tail ---


@pytest.mark.parametrize("layout", ["split", "chain"])
def test_historical_cr_duplicate_across_archive_and_tail_refuses_owner(
    tmp_path: Path, layout: str
) -> None:
    """Repeating the pinned historical CR line in both archive and active tail fails closed."""
    case = _stage_historical_cr_owner(tmp_path, layout, "both", "pair")
    result = _owner_only(tmp_path, case)
    assert result["result"] == "refused"
    assert result["kind"] == "FullRuntimeRefused"
    assert "private" not in result


# --- P1: Active-to-archive rotation of the pinned historical CR pair ---


def _seal_active_pair_segment(stage: dict, *, replace_active: bool) -> dict:
    """Seal the active interior prefix (lead + pinned CR pair + after) into one new segment.

    Splits strictly on LF (never bytes.splitlines(), which splits bare CR) so the pinned CR
    pair remains intact between distinct valid first/last JSON rows in the new segment.
    """
    source = stage["source"]
    raw_active = source.read_bytes()
    assert raw_active.endswith(b"\n")
    lf_rows = [part + b"\n" for part in raw_active.split(b"\n")[:-1]]
    assert len(lf_rows) == 4, "expected lead, pinned CR pair, after, and remaining active tail row"
    new_segment = b"".join(lf_rows[:3])
    rest = lf_rows[3]

    old = stage["document"]
    segments = [
        (stage["archive"] / (entry["sha256"] + ".jsonl")).read_bytes()
        for entry in old["entries"]
    ] + [new_segment]
    document = chain.build_manifest(segments)
    assert chain.locate_pin(document, old["head"]) == len(old["entries"]) - 1
    assert document["head"] != old["head"]
    (stage["archive"] / (hashlib.sha256(new_segment).hexdigest() + ".jsonl")).write_bytes(
        new_segment
    )
    source.with_name("events.chain.json").write_bytes(chain.dump_manifest(document))
    if replace_active:
        fresh = source.with_name("events.jsonl.next")
        fresh.write_bytes(rest)
        os.replace(fresh, source)
    else:
        source.write_bytes(rest)
    return {
        "document": document,
        "identity": _identity(source),
        "generation": chain_source.make_chain_generation_token(
            document["total_bytes"], document["head"]
        ),
    }


@pytest.mark.parametrize("replace_active", [False, True], ids=["in-place", "replaced"])
def test_active_to_archive_rotation_of_pinned_cr_pair_requires_fresh_grant(
    tmp_path: Path, replace_active: bool
) -> None:
    """Rotating the pinned historical CR pair from active tail to archive refuses stale grants then accepts a fresh grant."""
    stage = _stage_historical_cr_owner(tmp_path, "chain", "active_interior", "pair")
    history = _logical(stage)
    first = _owner_only(tmp_path, stage)
    assert first["result"] == "ok" and first["private"] is True
    assert first["generation"] == stage["generation"]

    sealed = _seal_active_pair_segment(stage, replace_active=replace_active)
    assert _logical(dict(stage, document=sealed["document"])) == history

    # 1. Stale binding (untouched package), cold and with the old cursor: refused.
    stale_cold = _owner_only(tmp_path, stage)
    assert stale_cold["result"] == "refused" and stale_cold["kind"] == "FullRuntimeRefused"
    assert "private" not in stale_cold
    stale_warm = _owner_only(tmp_path, stage, previous=_previous(stage, first))
    assert stale_warm["result"] == "refused" and stale_warm["kind"] == "FullRuntimeRefused"
    assert "private" not in stale_warm

    # 2. Stale grant (descriptor updated to new head, grant left on old head): refused.
    half = _restage(stage, sealed, fresh_grant=False)
    assert half["digest"] != stage["digest"]
    stale_grant = _owner_only(tmp_path, half)
    assert stale_grant["result"] == "refused" and stale_grant["kind"] == "FullRuntimeRefused"
    assert "private" not in stale_grant

    # 3. Fresh grant for the rotated head: succeeds and binds the new generation.
    fresh = _restage(stage, sealed, fresh_grant=True)
    rebound = _owner_only(tmp_path, fresh)
    assert rebound["result"] == "ok" and rebound["private"] is True
    assert rebound["kind"] == "_PrivateBinding"
    assert rebound["generation"] == sealed["generation"] != stage["generation"]
    assert rebound["identity"] == sealed["identity"]
    assert rebound["offset"] == stage["offset"]

    # 4. Old-head cursor is refused under the fresh grant; new-head cursor restarts cleanly.
    old_cursor_refused = _owner_only(tmp_path, fresh, previous=_previous(stage, first))
    assert old_cursor_refused["result"] == "refused"
    assert old_cursor_refused["kind"] == "FullRuntimeRefused"
    again = _owner_only(tmp_path, fresh, previous=_previous(fresh, rebound))
    assert again["result"] == "ok" and again["offset"] == rebound["offset"]


# --- P1: Split-layout descriptor/policy mismatch stale grant (offline tmp_path only) ---


@pytest.mark.parametrize("place", ["archive", "active"])
@pytest.mark.parametrize("mismatch", ["descriptor_stale_grant", "policy_mismatch_grant"])
def test_split_layout_descriptor_or_policy_mismatch_refuses_stale_grant(
    tmp_path: Path, place: str, mismatch: str
) -> None:
    """Split-layout owner refuses stale descriptor or policy grants, then accepts a matching grant."""
    stage = _stage_historical_cr_owner(tmp_path, "split", place, "pair")
    ok = _owner_only(tmp_path, stage)
    assert ok["result"] == "ok" and ok["private"] is True

    grant_name = "wd-mind-owner-history.json"
    descriptor_name = "wd-mind-history-prefix.json"
    original_grant = (stage["bundle"] / grant_name).read_bytes()
    original_descriptor = (stage["bundle"] / descriptor_name).read_bytes()

    if mismatch == "descriptor_stale_grant":
        archived_bytes = (stage["archive"] / (stage["prefix"] + ".jsonl")).read_bytes()
        last_line = stage["source"].read_bytes().split(b"\n")[-2]
        extra = suite.canonical(
            dict(json.loads(last_line), message="ordinary synthetic split append row")
        ) + b"\n"
        with stage["source"].open("ab") as writer:
            writer.write(extra)
        grown = archived_bytes + stage["source"].read_bytes()
        new_prefix = hashlib.sha256(grown).hexdigest()
        new_descriptor = suite.canonical(
            {
                "schema": "wd.mind-history-prefix.v1",
                "offset": len(grown),
                "file_identity": stage["identity"],
                "generation": stage["generation"],
                "prefix_sha256": new_prefix,
            }
        )
        # Update descriptor only; leave grant pointing at old descriptor_sha256.
        stale = _put(stage, descriptor_name, new_descriptor)
        stale = dict(stale, offset=len(grown), prefix=new_prefix)
        refused = _owner_only(tmp_path, stale)
        assert refused["result"] == "refused" and refused["kind"] == "FullRuntimeRefused"
        assert "private" not in refused

        # Positive control: pairing a fresh grant for new_descriptor succeeds.
        fresh_grant = suite.canonical(
            {
                "schema": "wd.mind-owner-history.v1",
                "refresh": "same_generation_append_only",
                "identifier_policy_sha256": hashlib.sha256(POLICY).hexdigest(),
                "descriptor_sha256": hashlib.sha256(new_descriptor).hexdigest(),
            }
        )
        refreshed = _put(stale, grant_name, fresh_grant)
        accepted = _owner_only(tmp_path, refreshed)
        assert accepted["result"] == "ok" and accepted["private"] is True
        assert accepted["offset"] == len(grown)
    else:
        bad_policy_grant = suite.canonical(
            {
                "schema": "wd.mind-owner-history.v1",
                "refresh": "same_generation_append_only",
                "identifier_policy_sha256": "0" * 64,
                "descriptor_sha256": hashlib.sha256(original_descriptor).hexdigest(),
            }
        )
        bad = _put(stage, grant_name, bad_policy_grant)
        refused = _owner_only(tmp_path, bad)
        assert refused["result"] == "refused" and refused["kind"] == "FullRuntimeRefused"
        assert "private" not in refused

        # Positive control: restoring the matching policy grant succeeds.
        restored = _put(bad, grant_name, original_grant)
        assert restored["digest"] == stage["digest"]
        accepted = _owner_only(tmp_path, restored)
        assert accepted["result"] == "ok" and accepted["private"] is True


# --- B1: Synthetic interrupted seal refusal on rolling-chain owner ---


@pytest.mark.parametrize("fault", ["seal_intent", "part_file", "unreset_active_copy"])
def test_interrupted_seal_artifacts_refuse_owner(tmp_path: Path, fault: str) -> None:
    """Interrupted seal leftovers (intent, .part, or unreset active copy) fail closed."""
    stage = _stage_historical_cr_owner(tmp_path, "chain", "active_interior", "pair")
    assert _owner_only(tmp_path, stage)["private"] is True

    source = stage["source"]
    raw_active = source.read_bytes()
    lf_rows = [part + b"\n" for part in raw_active.split(b"\n")[:-1]]
    pending_segment = b"".join(lf_rows[:3])

    if fault == "seal_intent":
        artifact = source.with_name("events.seal-intent.json")
        artifact.write_bytes(b'{"schema":"wd.bridge-seal-intent.v1"}\n')
        refused = _owner_only(tmp_path, stage)
        assert refused["result"] == "refused" and refused["kind"] == "FullRuntimeRefused"
        assert "private" not in refused
        artifact.unlink()
        assert _owner_only(tmp_path, stage)["private"] is True
    elif fault == "part_file":
        part = stage["archive"] / (hashlib.sha256(pending_segment).hexdigest() + ".jsonl.part")
        part.write_bytes(pending_segment)
        refused = _owner_only(tmp_path, stage)
        assert refused["result"] == "refused" and refused["kind"] == "FullRuntimeRefused"
        assert "private" not in refused
        part.unlink()
        assert _owner_only(tmp_path, stage)["private"] is True
    else:
        # Seal pending_segment into archive + events.chain.json WITHOUT resetting events.jsonl.
        old = stage["document"]
        segments = [
            (stage["archive"] / (entry["sha256"] + ".jsonl")).read_bytes()
            for entry in old["entries"]
        ] + [pending_segment]
        document = chain.build_manifest(segments)
        (stage["archive"] / (hashlib.sha256(pending_segment).hexdigest() + ".jsonl")).write_bytes(
            pending_segment
        )
        source.with_name("events.chain.json").write_bytes(chain.dump_manifest(document))
        unreset_logical = b"".join(segments) + raw_active
        unreset_sealed = {
            "document": document,
            "identity": _identity(source),
            "generation": chain_source.make_chain_generation_token(
                document["total_bytes"], document["head"]
            ),
        }
        unreset_stage = _restage(
            dict(
                stage,
                offset=len(unreset_logical),
                prefix=hashlib.sha256(unreset_logical).hexdigest(),
            ),
            unreset_sealed,
            fresh_grant=True,
        )
        refused = _owner_only(tmp_path, unreset_stage)
        assert refused["result"] == "refused" and refused["kind"] == "FullRuntimeRefused"
        assert "private" not in refused
