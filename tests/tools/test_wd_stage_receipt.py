# SPDX-License-Identifier: BUSL-1.1
"""Fail-closed StageOnly receipt. No deploy and no live host probe."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools import wd_stage_receipt as stage  # noqa: E402
from tools.wd_stage_receipt import (  # noqa: E402
    RAM_FLOOR_BYTES,
    attach_verified_signature,
    bind_stage_output,
    build_stage_receipt,
    git_blob_id,
    measurement_bytes,
    one_byte_change_rejected,
    sha256_hex,
)

COMMIT = "9961be3dc783c82223402124d7a8376d191e2d87"
BASE = "a54a766cdfbb3ffb86b032a9a2932f7c138fdcd7"
BODY = b"manifest-v1\n"
BLOB = git_blob_id(BODY)
SHA = sha256_hex(BODY)

VERSIONS = {
    "python-3.11": "3.11.18",
    "python-3.12": "3.12.16",
    "python-3.13": "3.13.7",
    "powershell-5.1": "5.1.19041.4522",
    "powershell-7": "7.5.0",
}


def _good(**overrides):
    fields = dict(
        commit=COMMIT,
        base=BASE,
        dirty=False,
        blobs={"tools/wd_stage_receipt.py": BLOB},
        versions_run=dict(VERSIONS),
        free_ram_bytes=RAM_FLOOR_BYTES,
        commit_available_bytes=RAM_FLOOR_BYTES,
        peak_working_set_bytes=500_000_000,
        evidence=[{"surface": "tools/wd_stage_receipt.py", "sha256": SHA, "body": BODY}],
        digest_ok=False,
        tamper_rejected=False,
    )
    fields.update(overrides)
    return build_stage_receipt(**fields)


def test_pass_is_unsigned_intermediate_and_stays_inactive():
    receipt = _good()
    assert receipt["status"] == "pass"
    assert receipt["reasons"] == []
    assert receipt["accepted"] is False
    assert receipt["record_kind"] == "intermediate"
    assert receipt["signed"] is False
    assert receipt["commit"] == COMMIT
    assert receipt["base"] == BASE
    assert receipt["blobs"]["tools/wd_stage_receipt.py"] == BLOB
    assert receipt["evidence"][0]["sha256"] == SHA
    assert receipt["ram_floor_bytes"] == RAM_FLOOR_BYTES
    assert receipt["activation"] is False
    assert receipt["live_deploy"] is False
    assert receipt["carry_forward"] is False
    assert receipt["studies"] == "HOLD"


def test_dirty_tree_fails_closed():
    receipt = _good(dirty=True)
    assert receipt["status"] == "fail"
    assert "dirty_worktree" in receipt["reasons"]


def test_ram_and_commit_floor_refuse_exhausted_host():
    receipt = _good(free_ram_bytes=RAM_FLOOR_BYTES - 1, commit_available_bytes=RAM_FLOOR_BYTES - 1)
    assert receipt["status"] == "fail"
    assert "ram_below_floor" in receipt["reasons"]
    assert "commit_below_floor" in receipt["reasons"]


def test_floor_cannot_be_lowered_and_exact_boundary_holds():
    lowered = _good(free_ram_bytes=1, commit_available_bytes=1, ram_floor_bytes=0)
    assert lowered["status"] == "fail"
    assert lowered["ram_floor_bytes"] == RAM_FLOOR_BYTES
    assert "floor_lowered" in lowered["reasons"]
    assert "ram_below_floor" in lowered["reasons"]
    assert "commit_below_floor" in lowered["reasons"]
    at_floor = _good()
    assert at_floor["status"] == "pass"
    above = _good(ram_floor_bytes=RAM_FLOOR_BYTES + 1)
    assert above["status"] == "fail"
    assert "ram_below_floor" in above["reasons"]
    assert above["ram_floor_bytes"] == RAM_FLOOR_BYTES + 1


def test_lead_false_pass_is_rejected():
    receipt = build_stage_receipt(
        commit=COMMIT,
        base=BASE,
        dirty=False,
        blobs={"tools/wd_stage_receipt.py": "b" * 40},
        versions_run={"python-3.13": "3.13.0"},
        free_ram_bytes=1,
        commit_available_bytes=1,
        peak_working_set_bytes=0,
        evidence=[{"surface": "launcher", "digest": "c" * 40}],
        digest_ok=True,
        tamper_rejected=True,
        ram_floor_bytes=0,
    )
    assert receipt["status"] == "fail"
    assert receipt["accepted"] is False
    assert receipt["record_kind"] == "intermediate"
    assert receipt["versions_missing"] == [
        "python-3.11",
        "python-3.12",
        "powershell-5.1",
        "powershell-7",
    ]
    assert "version_not_run" in receipt["reasons"]
    assert "floor_lowered" in receipt["reasons"]
    assert "ram_below_floor" in receipt["reasons"]
    assert "commit_below_floor" in receipt["reasons"]
    assert "peak_not_positive" in receipt["reasons"]
    assert "evidence_invalid" in receipt["reasons"]
    assert "digest_rejected" in receipt["reasons"]
    assert receipt["digest_ok"] is False
    assert receipt["tamper_rejected"] is False


def test_real_sha256_is_accepted_and_git_id_is_not_evidence():
    receipt = _good()
    assert receipt["status"] == "pass"
    assert len(receipt["evidence"][0]["sha256"]) == 64
    assert len(BLOB) == 40
    assert receipt["evidence"][0]["sha256"] != BLOB
    rejected = _good(evidence=[{"surface": "tools/wd_stage_receipt.py", "digest": BLOB, "body": BODY}])
    assert rejected["status"] == "fail"
    assert "evidence_invalid" in rejected["reasons"]


def test_supplied_booleans_do_not_decide():
    lying_pass = _good(
        evidence=[{"surface": "tools/wd_stage_receipt.py", "sha256": "ab" * 32, "body": BODY}],
        digest_ok=True,
        tamper_rejected=True,
    )
    assert lying_pass["status"] == "fail"
    assert "digest_rejected" in lying_pass["reasons"]
    measured = _good(digest_ok=False, tamper_rejected=False)
    assert measured["status"] == "pass"
    assert measured["digest_ok"] is True
    assert measured["tamper_rejected"] is True


def test_missing_evidence_fails():
    receipt = _good(evidence=[])
    assert receipt["status"] == "fail"
    assert "evidence_missing" in receipt["reasons"]
    assert "digest_rejected" in receipt["reasons"]
    assert "tamper_not_rejected" in receipt["reasons"]


def test_each_touched_surface_needs_its_own_file_bytes(tmp_path):
    other = b"other-surface\n"
    path = tmp_path / "other.py"
    path.write_bytes(other)
    receipt = _good(
        blobs={
            "tools/wd_stage_receipt.py": BLOB,
            "tools/other.py": git_blob_id(other),
        },
        evidence=[
            {"surface": "tools/wd_stage_receipt.py", "sha256": SHA, "body": BODY},
            {"surface": "tools/other.py", "sha256": sha256_hex(other), "path": str(path)},
        ],
    )
    assert receipt["status"] == "pass"
    missing = _good(
        blobs={
            "tools/wd_stage_receipt.py": BLOB,
            "tools/other.py": git_blob_id(other),
        },
    )
    assert missing["status"] == "fail"
    assert "evidence_unscoped" in missing["reasons"]
    unread = _good(evidence=[{"surface": "tools/wd_stage_receipt.py", "sha256": SHA}])
    assert unread["status"] == "fail"
    assert "evidence_unverified" in unread["reasons"]


def test_version_keys_must_match_and_a_missing_runner_is_not_a_pass():
    receipt = _good(versions_run={"python-3.13": "3.13.0", "python-3.11": None})
    assert receipt["status"] == "fail"
    assert "python-3.11" in receipt["versions_missing"]
    assert "python-3.12" in receipt["versions_missing"]
    assert "version_not_run" in receipt["reasons"]
    mismatch = _good(versions_run={**VERSIONS, "python-3.11": "3.13.0", "powershell-7": "5.1.0"})
    assert mismatch["status"] == "fail"
    assert "version_mismatch" in mismatch["reasons"]
    assert "python-3.11" not in mismatch["versions_run"]
    assert "powershell-7" not in mismatch["versions_run"]
    edges = _good(versions_run={**VERSIONS, "powershell-5.1": "5.10.0", "powershell-7": "70"})
    assert edges["status"] == "fail"
    assert "version_mismatch" in edges["reasons"]
    assert _good(versions_run={**VERSIONS, "python-3.11": "3.110"})["status"] == "fail"
    assert _good(versions_run={**VERSIONS, "powershell-7": "7"})["status"] == "pass"


def test_one_byte_change_changes_blob_id_and_empty_fails():
    body = b"manifest-v1\n"
    assert one_byte_change_rejected(body) is True
    assert git_blob_id(body) != git_blob_id(body.replace(b"1", b"2"))
    assert git_blob_id(b"a\nb") != git_blob_id(b"a\r\nb")
    assert one_byte_change_rejected(b"") is False
    empty = _good(evidence=[{"surface": "tools/wd_stage_receipt.py", "sha256": sha256_hex(b""), "body": b""}])
    assert empty["status"] == "fail"
    assert "tamper_not_rejected" in empty["reasons"] or "blob_mismatch" in empty["reasons"]


def test_peak_must_be_positive():
    missing = _good(peak_working_set_bytes=None)
    assert missing["status"] == "fail"
    assert "peak_missing" in missing["reasons"]
    zero = _good(peak_working_set_bytes=0)
    assert zero["status"] == "fail"
    assert "peak_not_positive" in zero["reasons"]
    assert _good(peak_working_set_bytes=1)["status"] == "pass"


def test_bool_is_not_a_byte_count():
    receipt = _good(free_ram_bytes=True)
    assert receipt["status"] == "fail"
    assert "ram_invalid" in receipt["reasons"]


def _signature_over(body: bytes) -> dict:
    import base64

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    key = ec.generate_private_key(ec.SECP256R1())
    der = key.sign(body, ec.ECDSA(hashes.SHA256()))
    raw_r, raw_s = decode_dss_signature(der)
    public = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return {
        "algorithm": "ECDSA-P256-SHA256-P1363",
        "public_spki": base64.b64encode(public).decode("ascii"),
        "signature": base64.b64encode(raw_r.to_bytes(32, "big") + raw_s.to_bytes(32, "big")).decode("ascii"),
        "receipt_sha256": sha256_hex(body),
        "signed": True,
        "valid": True,
    }


def test_missing_verifier_is_unsigned_and_ignores_accepted_flag(monkeypatch, tmp_path):
    def _missing(public_spki, signature_b64, body):
        raise ImportError("verifier absent")

    monkeypatch.setattr(stage, "_verify_ecdsa", _missing)
    receipt = _good()
    receipt["accepted"] = True
    receipt["signed"] = True
    body = measurement_bytes(receipt)
    assert b'"accepted"' not in body
    assert b'"signed"' not in body
    assert SHA.encode("ascii") in body
    signature = {
        "algorithm": "ECDSA-P256-SHA256-P1363",
        "public_spki": "AA==",
        "signature": "AA==",
        "receipt_sha256": sha256_hex(body),
        "signed": True,
        "valid": True,
    }
    result = attach_verified_signature(receipt, body, signature, {"tools/wd_stage_receipt.py": BODY})
    assert result["signed"] is False
    assert result["accepted"] is False
    assert result["record_kind"] == "intermediate"
    assert result["status"] == "fail"
    assert "signature_unverifiable" in result["reasons"]
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_bytes(body)
    (tmp_path / "receipt.json.sig").write_text(
        __import__("json").dumps({
            "algorithm": "ECDSA-P256-SHA256-P1363",
            "public_spki": "AA==",
            "signature": "AA==",
            "receipt_sha256": sha256_hex(body),
            "accepted": True,
            "signed": True,
        }),
        encoding="utf-8",
    )
    bound = bind_stage_output(receipt_path, {})
    assert bound["signed"] is False
    assert bound["accepted"] is False
    assert bound["record_kind"] == "intermediate"
    assert "signature_unverifiable" in bound["reasons"]


def test_real_signature_binds_tmp_measurements_when_verifier_is_present(tmp_path):
    try:
        __import__("cryptography")
    except ImportError:
        receipt = _good()
        body = measurement_bytes(receipt)
        refused = attach_verified_signature(
            receipt,
            body,
            {
                "algorithm": "ECDSA-P256-SHA256-P1363",
                "public_spki": "AA==",
                "signature": "AA==",
                "receipt_sha256": sha256_hex(body),
                "accepted": True,
            },
            {"tools/wd_stage_receipt.py": BODY},
        )
        assert refused["signed"] is False
        assert refused["accepted"] is False
        assert "signature_unverifiable" in refused["reasons"]
        return
    receipt = _good()
    receipt["accepted"] = True
    body = measurement_bytes(receipt)
    evidence = tmp_path / "surface.bin"
    evidence.write_bytes(BODY)
    signature = _signature_over(body)
    final = attach_verified_signature(receipt, body, signature, {"tools/wd_stage_receipt.py": evidence.read_bytes()})
    assert final["signed"] is True
    assert final["accepted"] is True
    assert final["record_kind"] == "final"
    assert final["status"] == "pass"
    assert SHA.encode("ascii") in body
    assert final["activation"] is False
    unbound = dict(receipt)
    unbound["evidence"] = [{"surface": "tools/wd_stage_receipt.py", "sha256": "ab" * 32}]
    refused = attach_verified_signature(unbound, body, signature, {"tools/wd_stage_receipt.py": BODY})
    assert refused["signed"] is False
    assert refused["accepted"] is False
    assert "evidence_unbound" in refused["reasons"]
    boolean_only = attach_verified_signature(receipt, body, {"signed": True, "valid": True, "accepted": True}, {"tools/wd_stage_receipt.py": BODY})
    assert boolean_only["accepted"] is False
    assert boolean_only["signed"] is False
    receipt_path = tmp_path / "receipt.json"
    stored = dict(receipt)
    stored["accepted"] = True
    stored["signed"] = True
    receipt_path.write_bytes(measurement_bytes(stored))
    (tmp_path / "receipt.json.sig").write_text(__import__("json").dumps(signature), encoding="utf-8")
    bound = bind_stage_output(receipt_path, {})
    assert bound["signed"] is True
    assert bound["accepted"] is False
    assert bound["record_kind"] == "final"
    assert SHA in receipt_path.read_text(encoding="utf-8")
