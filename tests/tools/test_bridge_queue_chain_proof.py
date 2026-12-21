# SPDX-License-Identifier: Apache-2.0
"""Offline proof fixtures. No real bridge or global mutexes."""
import hashlib
import json
import os

import pytest

from tools import bridge_accepted_queue_preflight as queue
from tools import bridge_segment_chain as chain
from waggledance.core import bridge_log_reader as reader
from test_bridge_accepted_queue_preflight import (
    _check, _check_with_child_effect, _paths, _pinned_bundle, _pinned_check, _receipt, _result,
    isolate_preflight_kernel_names,  # noqa: F401
)

PIN = "WD_BRIDGE_EXPECTED_HISTORY"
ROW = b'{"a":1}' + b"\r\n"
TAIL = b'{"a":2}' + b"\n"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def layout(tmp_path, monkeypatch, mode):
    root, active = _paths(tmp_path)
    archive = active.parent / "archive"
    archive.mkdir()
    active.write_bytes(TAIL)
    if mode == "chain":
        doc = chain.build_manifest([ROW])
        marker = active.with_name("events.chain.json")
        marker.write_bytes(chain.dump_manifest(doc))
        with reader._open_log(active) as stream:
            identity = reader._file_identity(stream)
        pin = f"wd-history-chain-v1-{len(ROW)}-{doc['head']}|{identity}|{len(ROW+TAIL)}|{sha(ROW+TAIL)}"
        segment = archive / f"{sha(ROW)}.jsonl"
    else:
        pin = f"wd-history-v1-{len(ROW)}-{len(ROW+TAIL)}-{sha(ROW+TAIL)}"
        marker = active.with_name("events.generation.json")
        marker.write_bytes(json.dumps({"generation": pin}).encode())
        segment = archive / f"{sha(ROW+TAIL)}.jsonl"
    segment.write_bytes(ROW)
    monkeypatch.setenv(PIN, pin)
    return root, active, marker, segment


@pytest.mark.parametrize("mode", ["chain", "split"])
@pytest.mark.parametrize("status", ["dry_run", "canonical_proof_deferred", "already_delivered"])
def test_sealed_duplicate(tmp_path, monkeypatch, mode, status):
    root, active, _, _ = layout(tmp_path, monkeypatch, mode)
    receipt = _receipt(root, [_result(status, digest=sha(ROW), wal_bytes=ROW)])
    report = _check(root, active, receipt)
    assert report["complete"], report
    assert report["resolved_duplicates"][0]["resolution"] == "exact_canonical_row"


@pytest.mark.parametrize("mode", ["chain", "split"])
def test_prefix_excludes_child_append(tmp_path, monkeypatch, mode):
    _, active, _, _ = layout(tmp_path, monkeypatch, mode)
    before = queue._bind_canonical_prefix(active)
    later = b'{"later":true}\n'
    with active.open("ab") as stream:
        stream.write(later)
    queue._verify_canonical_prefix(active, before)
    assert before.row_hashes == {sha(ROW), sha(TAIL)}
    assert before.boundary == len(ROW + TAIL)
    with queue._canonical_proof_lease(active) as (rows, digest):
        assert rows == {sha(ROW), sha(TAIL), sha(later)}
        assert digest == sha(ROW + TAIL + later)


@pytest.mark.parametrize("mode", ["chain", "split"])
@pytest.mark.parametrize("fault", ["gap", "rewrite", "replace", "marker", "intent", "unset", "pin", "link"])
def test_refuse_drift(tmp_path, monkeypatch, mode, fault):
    _, active, marker, segment = layout(tmp_path, monkeypatch, mode)
    before = queue._bind_canonical_prefix(active)
    if fault == "gap":
        segment.unlink()
    elif fault == "rewrite":
        segment.write_bytes(ROW.replace(b"1", b"3"))
    elif fault in ("replace", "marker"):
        target = marker if fault == "marker" else segment
        copy = tmp_path / "replacement"
        copy.write_bytes(target.read_bytes())
        copy.replace(target)
    elif fault == "intent":
        active.with_name("events.seal-intent.json").touch()
    elif fault == "unset":
        monkeypatch.delenv(PIN)
    elif fault == "pin":
        monkeypatch.setenv(PIN, os.environ[PIN][:-1] + "z")
    else:
        os.link(segment, tmp_path / "alias")
    with pytest.raises((ValueError, OSError)):
        queue._verify_canonical_prefix(active, before)
    if fault not in ("replace", "marker"):
        with pytest.raises((ValueError, OSError)):
            queue._complete_canonical_row_hashes(active)


@pytest.mark.parametrize("mode", ["chain", "split"])
def test_gap_cannot_prove_active_duplicate(tmp_path, monkeypatch, mode):
    root, active, _, segment = layout(tmp_path, monkeypatch, mode)
    segment.unlink()
    receipt = _receipt(root, [_result("dry_run", digest=sha(TAIL), wal_bytes=TAIL)])
    assert not _check(root, active, receipt)["complete"]


@pytest.mark.parametrize("mode", ["chain", "split"])
def test_missing_pinned_dependencies_never_spawn(tmp_path, monkeypatch, mode):
    code, calls = _pinned_bundle(tmp_path, monkeypatch)
    monkeypatch.setenv(PIN, "wd-history-" + ("chain-" if mode == "chain" else "") + "v1-invalid")
    result = _pinned_check(tmp_path, code, calls)
    assert not calls and result["decision"] == "accepted_queue_drain_helper_untrusted"


@pytest.mark.parametrize("mode", ["chain", "split"])
@pytest.mark.parametrize("target", ["active", "segment", "marker"])
def test_hold_refuses_mutation(tmp_path, monkeypatch, mode, target):
    _, active, marker, segment = layout(tmp_path, monkeypatch, mode)
    leaf = {"active": active, "segment": segment, "marker": marker}[target]
    with pytest.raises((ValueError, OSError)):
        with queue._canonical_proof_lease(active):
            with leaf.open("ab") as stream:
                stream.write(b"x")


def test_two_segments_and_large_row(tmp_path, monkeypatch):
    _, active, marker, _ = layout(tmp_path, monkeypatch, "chain")
    large = b'{"a":"' + b"x" * (2**20 + 1) + b'"}\n'
    part = active.parent / "archive" / f"{sha(large)}.jsonl"
    part.write_bytes(large)
    doc = chain.build_manifest([ROW, large])
    marker.write_bytes(chain.dump_manifest(doc))
    identity = os.environ[PIN].split("|")[1]
    sealed = ROW + large
    pin = f"wd-history-chain-v1-{len(sealed)}-{doc['head']}|{identity}|{len(sealed)}|{sha(sealed)}"
    monkeypatch.setenv(PIN, pin)
    assert queue._complete_canonical_row_hashes(active) == (
        {sha(ROW), sha(large), sha(TAIL)}, sha(sealed + TAIL))
    part.unlink()
    with pytest.raises((ValueError, OSError)):
        queue._complete_canonical_row_hashes(active)


@pytest.mark.parametrize("mode", ["chain", "split"])
def test_valid_syntax_wrong_digest(tmp_path, monkeypatch, mode):
    _, active, _, _ = layout(tmp_path, monkeypatch, mode)
    monkeypatch.setenv(PIN, os.environ[PIN][:-64] + "0" * 64)
    with pytest.raises((ValueError, OSError)):
        queue._complete_canonical_row_hashes(active)


@pytest.mark.parametrize("mode", ["chain", "split"])
def test_same_bytes_active_replacement(tmp_path, monkeypatch, mode):
    _, active, _, _ = layout(tmp_path, monkeypatch, mode)
    binding = queue._bind_canonical_prefix(active)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(active.read_bytes())
    replacement.replace(active)
    with pytest.raises((ValueError, OSError)):
        queue._verify_canonical_prefix(active, binding)
    if mode == "chain":
        with pytest.raises((ValueError, OSError)):
            queue._complete_canonical_row_hashes(active)


@pytest.mark.parametrize("mode", ["chain", "split"])
def test_pinned_input_closure(tmp_path, monkeypatch, mode):
    code, calls = _pinned_bundle(tmp_path, monkeypatch)
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    layout(fixture, monkeypatch, mode)
    manifest = code.parent / "deployment-manifest.json"
    doc = json.loads(manifest.read_bytes())
    extras = [".agent-bridge/bin/BridgeLogReader.ps1"]
    if mode == "chain":
        extras += [".agent-bridge/bin/BridgeVerifiedChain.ps1", "tools/bridge_chain_source.py",
                   "tools/bridge_segment_chain.py", "waggledance/core/bridge_log_reader.py"]
    for relative in extras:
        path = code / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"# fixture")
        doc["files"]["tools-bootstrap/" + relative] = sha(path.read_bytes())
    manifest.write_bytes(json.dumps(doc).encode())
    monkeypatch.setenv(queue.MANIFEST_ANCHOR_ENV, sha(manifest.read_bytes()))
    drain = code / ".agent-bridge/bin/Drain-AcceptedBridgeQueue.ps1"
    _, env = queue._verified_pinned_drain(code, drain)
    assert PIN not in env  # Dry-run defers proof to the parent.
    for relative in extras:
        path = code / relative
        path.write_bytes(b"# changed")
        with pytest.raises(ValueError):
            queue._verified_pinned_drain(code, drain)
        path.write_bytes(b"# fixture")
    assert not calls


@pytest.mark.parametrize("mode", ["chain", "split"])
@pytest.mark.parametrize("action", ["child_append", "swap_marker", "remove_segment", "intent"])
def test_changes_during_child(tmp_path, monkeypatch, mode, action):
    root, active, marker, segment = layout(tmp_path, monkeypatch, mode)
    row = b'{"child":true}\n' if action == "child_append" else ROW
    result = _result("canonical_proof_deferred", digest=sha(row), wal_bytes=row)
    receipt = _receipt(root, [result])

    def effect():
        if action == "child_append":
            with active.open("ab") as stream:
                stream.write(row)
        elif action == "swap_marker":
            replacement = tmp_path / "other"
            replacement.write_bytes(marker.read_bytes())
            replacement.replace(marker)
        elif action == "remove_segment":
            segment.unlink()
        else:
            active.with_name("events.seal-intent.json").touch()

    report, calls = _check_with_child_effect(root, active, receipt, effect)
    assert len(calls) == 1
    assert not report["complete"]
    assert not report["resolved_duplicates"]


@pytest.fixture(params=["plain", "split", "chain"])
def active_history(tmp_path, monkeypatch, request):
    if request.param == "plain":
        _, active = _paths(tmp_path)
        monkeypatch.delenv(PIN, raising=False)
        active.write_bytes(TAIL)
        sealed = b""
    else:
        _, active, _, _ = layout(tmp_path, monkeypatch, request.param)
        sealed = ROW
    # A complete unpinned row distinguishes the binding from the launch pin.
    extra = b'{"a":3}\n'
    with active.open("ab") as writer:
        writer.write(extra)
    return active, sealed + TAIL + extra


def _watch_queue_hash(patch, probe):
    # Replace just the queue module's reference, never global hashlib.
    from types import SimpleNamespace

    class WatchedDigest:
        def __init__(self):
            self.digest = hashlib.sha256()

        def __getattr__(self, name):
            return getattr(self.digest, name)

        def update(self, data):
            # Split mode also hashes marker JSON before the cutoff is taken.
            if ROW in bytes(data) or TAIL in bytes(data):
                probe()
            self.digest.update(data)

    def watched(*args, **kwargs):
        digest = WatchedDigest()
        if args or kwargs:
            digest.update(*args, **kwargs)
        return digest

    patch.setattr(queue, "hashlib", SimpleNamespace(sha256=watched))


@pytest.mark.skipif(os.name != "nt", reason="Windows handle sharing")
@pytest.mark.parametrize("grow", [False, True], ids=["open", "append"])
def test_pre_child_hash_allows_writer_at_fixed_cutoff(active_history, monkeypatch, grow):
    active, original = active_history
    later = b'{"later":true}\n'
    probes = []
    with active.open("ab"):
        pass

    def probe():
        with active.open("ab") as writer:
            if grow and not probes:
                writer.write(later)
        probes.append(True)

    with monkeypatch.context() as patch:
        _watch_queue_hash(patch, probe)
        bound = queue._bind_canonical_prefix(active)
    assert probes
    assert bound.boundary == len(original)
    assert bound.prefix_sha256 == sha(original)
    assert bound.row_hashes == {sha(row) for row in original.splitlines(keepends=True)}
    assert sha(later) not in bound.row_hashes
    queue._verify_canonical_prefix(active, bound)
    assert active.read_bytes().endswith(later) == grow
    if grow:
        assert sha(later) in queue._bind_canonical_prefix(active).row_hashes


@pytest.mark.skipif(os.name != "nt", reason="Windows handle sharing")
def test_final_proof_denies_writer_through_inventory(active_history, monkeypatch):
    active, original = active_history
    bound = queue._bind_canonical_prefix(active)
    probes = []

    def denied():
        with pytest.raises(PermissionError), active.open("ab"):
            pass
        probes.append(True)

    with active.open("ab"):
        pass
    with monkeypatch.context() as patch:
        _watch_queue_hash(patch, denied)
        with queue._canonical_proof_lease(active, bound) as (rows, digest):
            assert probes
            assert digest == sha(original)
            assert rows == bound.row_hashes
            denied()
    with active.open("ab"):
        pass


@pytest.mark.parametrize("fault", ["rewrite", "replace"])
def test_pre_child_binding_rejects_active_drift(active_history, tmp_path, fault):
    active, _ = active_history
    bound = queue._bind_canonical_prefix(active)
    data = active.read_bytes()
    if fault == "rewrite":
        # Same length, outside the launch pin but inside the pre-child cutoff.
        assert data.endswith(b'{"a":3}\n')
        active.write_bytes(data.replace(b'{"a":3}', b'{"a":4}'))
    else:
        replacement = tmp_path / "replacement"
        replacement.write_bytes(data)
        replacement.replace(active)
    with pytest.raises((ValueError, OSError)):
        queue._verify_canonical_prefix(active, bound)


@pytest.mark.parametrize("mode", ["chain", "split"])
def test_pinned_torn_at_open_refuses_until_complete(tmp_path, monkeypatch, mode):
    _, active, _, _ = layout(tmp_path, monkeypatch, mode)
    before = queue._bind_canonical_prefix(active)
    with active.open("ab") as writer:
        writer.write(b'{"later":')
    with pytest.raises(ValueError, match="incomplete logical history|does not end on LF"):
        queue._bind_canonical_prefix(active)
    with pytest.raises(ValueError, match="incomplete logical history|does not end on LF"):
        with queue._canonical_proof_lease(active, before):
            pytest.fail("incomplete row accepted by final duplicate proof")
    with active.open("ab") as writer:
        writer.write(b"true}\n")
    later_digest = sha(b'{"later":true}\n')
    assert later_digest not in before.row_hashes
    with queue._canonical_proof_lease(active, before) as (rows, _):
        assert later_digest in rows


def test_plain_torn_at_open_is_outside_pre_child_prefix(tmp_path, monkeypatch):
    _, active = _paths(tmp_path)
    monkeypatch.delenv(PIN, raising=False)
    active.write_bytes(TAIL + b'{"later":')
    before = queue._bind_canonical_prefix(active)
    assert before.boundary == len(TAIL)
    assert before.prefix_sha256 == sha(TAIL)
    assert before.row_hashes == {sha(TAIL)}
    with active.open("ab") as writer:
        writer.write(b"true}\n")
    assert sha(b'{"later":true}\n') in queue._bind_canonical_prefix(active).row_hashes


@pytest.mark.skipif(os.name != "nt", reason="Windows handle sharing")
@pytest.mark.parametrize("mode", ["chain", "split"])
@pytest.mark.parametrize("grow", [False, True], ids=["open", "append"])
def test_advisory_duplicate_scan_shares_active_until_final(tmp_path, monkeypatch, mode, grow):
    root, active, _, _ = layout(tmp_path, monkeypatch, mode)
    receipt = _receipt(root, [_result("dry_run", digest=sha(ROW), wal_bytes=ROW)])
    logical = queue._logical_proof
    attempts = []

    def observe(path, pin, bound=None, *, final=True):
        # The first bound scan follows the child. The initial prefix has no bound.
        if bound is not None and not attempts:
            def writer():
                if not attempts:
                    with active.open("ab") as stream:
                        if grow:
                            stream.write(b'{"later":true}\n')
                    attempts.append(True)
            _watch_queue_hash(monkeypatch, writer)
        return logical(path, pin, bound, final=final)

    monkeypatch.setattr(queue, "_logical_proof", observe)
    report = _check(root, active, receipt)
    assert attempts, report
    if grow:
        assert report["decision"] == "accepted_queue_canonical_proof_changed"
        assert not report["complete"]
    else:
        assert report["complete"], report
