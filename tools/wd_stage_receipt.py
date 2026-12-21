#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Fail-closed local StageOnly receipt. It does not deploy or push.

A pass measures a clean commit, git blob ids, a 3 GiB floor that the caller
cannot lower, a positive peak, and the five required interpreter versions.
Evidence is a SHA-256 of the file bytes. A 40-hex git id is not evidence.
Caller booleans are ignored. The only signature this module can create is an
in-memory ephemeral rehearsal key. The private key is discarded. accepted
means the measured bytes, the evidence files, and the git blobs are
self-consistent. It is not an operator identity, not an authentication of
who ran the measurement, and not authority for a gate. An unsigned record
stays intermediate. The caller must supply a private offline scratch
directory. The path check is a name and reparse check, not an ACL assurance.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Mapping

SCHEMA = "wd.stage-receipt.v2"
RAM_FLOOR_BYTES = 3 * 1024 * 1024 * 1024
_HEX40 = re.compile(r"^[0-9a-f]{40}\Z")
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}\Z")
_BLOB_LINE = re.compile(r"^100644 blob ([0-9a-f]{40})\t(.+)\Z")
_PY_LABEL = re.compile(r"^Python (3\.(11|12|13)(?:\.\d+)*)\Z")
_SIGNATURE_ALGORITHM = "ECDSA-P256-SHA256-P1363"

REQUIRED_VERSIONS = (
    ("python-3.11", re.compile(r"^3\.11(?:\.\d+)*\Z")),
    ("python-3.12", re.compile(r"^3\.12(?:\.\d+)*\Z")),
    ("python-3.13", re.compile(r"^3\.13(?:\.\d+)*\Z")),
    ("powershell-5.1", re.compile(r"^5\.1(?:\.\d+)*\Z")),
    ("powershell-7", re.compile(r"^7(?:\.\d+)*\Z")),
)


def git_blob_id(data: bytes) -> str:
    """Git blob id, so CRLF and LF stay different bytes."""
    if not isinstance(data, bytes):
        raise TypeError("blob bytes required")
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def sha256_hex(data: bytes) -> str:
    """Lower-case SHA-256 of file bytes. This is not a git id."""
    if not isinstance(data, bytes):
        raise TypeError("file bytes required")
    return hashlib.sha256(data).hexdigest()


def one_byte_change_rejected(data: bytes) -> bool:
    """True only when flipping one byte changes the blob id."""
    if not data:
        return False
    altered = bytearray(data)
    altered[0] ^= 0x01
    return git_blob_id(data) != git_blob_id(bytes(altered))


def _hex40(value: object) -> bool:
    return isinstance(value, str) and _HEX40.fullmatch(value) is not None


def _byte_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _add(reasons: list[str], code: str) -> None:
    if code not in reasons:
        reasons.append(code)


def _read_evidence_bytes(row: Mapping) -> bytes | None:
    """Return measured file bytes. A digest string alone is not bytes."""
    body = row.get("body")
    path = row.get("path")
    file_bytes = None
    if isinstance(path, str) and path:
        file_path = Path(path)
        if not file_path.is_file():
            return None
        file_bytes = file_path.read_bytes()
    if isinstance(body, bytes):
        if file_bytes is not None and file_bytes != body:
            raise ValueError("evidence_mismatch")
        return body
    return file_bytes


def build_stage_receipt(
    *,
    commit: object,
    base: object,
    dirty: object,
    blobs: object,
    versions_run: object,
    free_ram_bytes: object,
    commit_available_bytes: object,
    peak_working_set_bytes: object,
    evidence: object,
    digest_ok: object = None,
    tamper_rejected: object = None,
    ram_floor_bytes: int = RAM_FLOOR_BYTES,
) -> dict:
    """Return an unsigned intermediate receipt. Status passes only on measurements."""
    del digest_ok, tamper_rejected
    reasons: list[str] = []
    if dirty is not False:
        _add(reasons, "dirty_worktree")
    if not _hex40(commit):
        _add(reasons, "commit_invalid")
    if not _hex40(base):
        _add(reasons, "base_invalid")

    blob_ids: dict[str, str] = {}
    if not isinstance(blobs, Mapping) or not blobs:
        _add(reasons, "blobs_missing")
    else:
        for path, blob in blobs.items():
            if not isinstance(path, str) or not path or not _hex40(blob):
                _add(reasons, "blob_invalid")
                break
            blob_ids[path] = blob

    ran: dict[str, str] = {}
    missing: list[str] = []
    patterns = dict(REQUIRED_VERSIONS)
    if not isinstance(versions_run, Mapping):
        _add(reasons, "versions_missing")
        missing.extend(name for name, _pattern in REQUIRED_VERSIONS)
    else:
        for name, version in versions_run.items():
            if not isinstance(name, str) or not name:
                _add(reasons, "version_invalid")
                continue
            pattern = patterns.get(name)
            if pattern is None:
                if version is None or version == "" or not isinstance(version, str):
                    _add(reasons, "version_invalid")
                continue
            if version is None or version == "":
                missing.append(name)
                continue
            if not isinstance(version, str) or pattern.fullmatch(version) is None:
                _add(reasons, "version_mismatch")
                continue
            ran[name] = version
        for name, _pattern in REQUIRED_VERSIONS:
            if name not in ran and name not in missing:
                missing.append(name)
        if not versions_run and not missing:
            _add(reasons, "versions_missing")
        if missing:
            _add(reasons, "version_not_run")

    floor = RAM_FLOOR_BYTES
    if not _byte_count(ram_floor_bytes):
        _add(reasons, "ram_invalid")
    elif ram_floor_bytes < RAM_FLOOR_BYTES:
        _add(reasons, "floor_lowered")
    else:
        floor = ram_floor_bytes
    if not _byte_count(free_ram_bytes):
        _add(reasons, "ram_invalid")
    elif free_ram_bytes < floor:
        _add(reasons, "ram_below_floor")
    if not _byte_count(commit_available_bytes):
        _add(reasons, "commit_charge_invalid")
    elif commit_available_bytes < floor:
        _add(reasons, "commit_below_floor")
    if not _byte_count(peak_working_set_bytes):
        _add(reasons, "peak_missing")
    elif peak_working_set_bytes <= 0:
        _add(reasons, "peak_not_positive")

    rows: list[dict[str, str]] = []
    covered: set[str] = set()
    if not isinstance(evidence, list) or not evidence:
        _add(reasons, "evidence_missing")
    else:
        for row in evidence:
            if not isinstance(row, Mapping):
                _add(reasons, "evidence_invalid")
                break
            surface = row.get("surface")
            digest = row.get("sha256", row.get("digest"))
            if not isinstance(digest, str) or _HEX64.fullmatch(digest) is None:
                _add(reasons, "evidence_invalid")
                break
            if not isinstance(surface, str) or not surface or surface not in blob_ids or surface in covered:
                _add(reasons, "evidence_unscoped")
                break
            try:
                file_bytes = _read_evidence_bytes(row)
            except ValueError:
                _add(reasons, "evidence_mismatch")
                break
            if file_bytes is None:
                _add(reasons, "evidence_unverified")
                break
            actual = sha256_hex(file_bytes)
            if actual != digest.lower():
                _add(reasons, "digest_rejected")
                break
            if git_blob_id(file_bytes) != blob_ids[surface]:
                _add(reasons, "blob_mismatch")
                break
            if not one_byte_change_rejected(file_bytes):
                _add(reasons, "tamper_not_rejected")
                break
            covered.add(surface)
            rows.append({"surface": surface, "sha256": actual})
    for path in blob_ids:
        if path not in covered:
            _add(reasons, "evidence_unscoped")
            break
    complete = bool(blob_ids) and covered == set(blob_ids)
    if not complete or "digest_rejected" in reasons or "evidence_unverified" in reasons:
        _add(reasons, "digest_rejected")
    if not complete or "tamper_not_rejected" in reasons:
        _add(reasons, "tamper_not_rejected")

    status = "pass" if not reasons else "fail"
    return {
        "schema": SCHEMA,
        "status": status,
        "accepted": False,
        "record_kind": "intermediate",
        "signed": False,
        "reasons": reasons,
        "commit": commit if _hex40(commit) else None,
        "base": base if _hex40(base) else None,
        "dirty": dirty is True,
        "blobs": blob_ids,
        "versions_run": ran,
        "versions_missing": missing,
        "free_ram_bytes": free_ram_bytes if _byte_count(free_ram_bytes) else None,
        "commit_available_bytes": commit_available_bytes if _byte_count(commit_available_bytes) else None,
        "peak_working_set_bytes": peak_working_set_bytes if _byte_count(peak_working_set_bytes) and peak_working_set_bytes > 0 else None,
        "ram_floor_bytes": floor,
        "evidence": rows,
        "digest_ok": complete and "digest_rejected" not in reasons,
        "tamper_rejected": complete and "tamper_not_rejected" not in reasons,
        "activation": False,
        "live_deploy": False,
        "carry_forward": False,
        "studies": "HOLD",
    }


_MEASUREMENT_FIELDS = (
    "schema", "status", "reasons", "commit", "base", "dirty", "blobs",
    "versions_run", "versions_missing", "free_ram_bytes", "commit_available_bytes",
    "peak_working_set_bytes", "ram_floor_bytes", "evidence", "digest_ok",
    "tamper_rejected", "activation", "live_deploy", "carry_forward", "studies",
)


def measurement_bytes(receipt: Mapping) -> bytes:
    """Bytes a signature covers. Accepted and signed flags are not part of them."""
    measured = {key: receipt[key] for key in _MEASUREMENT_FIELDS if key in receipt}
    return json.dumps(measured, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def canonical_receipt_bytes(receipt: Mapping) -> bytes:
    """Stable measurement bytes. This tool does not sign them."""
    return measurement_bytes(receipt)


def _evidence_in_body(body: bytes, receipt: Mapping) -> bool:
    rows = receipt.get("evidence")
    if not isinstance(rows, list) or not rows:
        return False
    for row in rows:
        digest = row.get("sha256") if isinstance(row, Mapping) else None
        if not isinstance(digest, str) or digest.encode("ascii") not in body:
            return False
    return True


def _verify_ecdsa(public_spki: str, signature_b64: str, body: bytes) -> None:
    """Verify one existing signature. ImportError means the verifier is absent."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    public_key = serialization.load_der_public_key(base64.b64decode(public_spki))
    raw_sig = base64.b64decode(signature_b64)
    if len(raw_sig) != 64 or not isinstance(public_key, ec.EllipticCurvePublicKey):
        raise ValueError("signature_invalid")
    der = encode_dss_signature(
        int.from_bytes(raw_sig[:32], "big"),
        int.from_bytes(raw_sig[32:], "big"),
    )
    public_key.verify(der, body, ec.ECDSA(hashes.SHA256()))


def verify_receipt_signature(body: bytes, signature_doc: Mapping) -> tuple[bool, str]:
    """Verify an existing P1363 signature. Never creates one."""
    if not isinstance(body, bytes) or not isinstance(signature_doc, Mapping):
        return False, "signature_invalid"
    if signature_doc.get("valid") is True or signature_doc.get("signed") is True:
        if "signature" not in signature_doc:
            return False, "signature_invalid"
    if signature_doc.get("algorithm") != _SIGNATURE_ALGORITHM:
        return False, "signature_invalid"
    claimed = signature_doc.get("receipt_sha256")
    if not isinstance(claimed, str) or claimed.lower() != sha256_hex(body):
        return False, "signature_invalid"
    try:
        _verify_ecdsa(signature_doc["public_spki"], signature_doc["signature"], body)
    except ImportError:
        return False, "signature_unverifiable"
    except Exception:
        return False, "signature_invalid"
    return True, ""


def attach_verified_signature(
    receipt: Mapping,
    body: bytes,
    signature_doc: Mapping,
    measured_files: Mapping[str, bytes] | None = None,
) -> dict:
    """Accept only a signature over the measurement bytes, rebound to file bytes.

    ``accepted`` and ``signed`` on the input are ignored. A missing verifier
    stays unsigned. This function does not create a signature.
    """
    recorded = {
        key: value for key, value in dict(receipt).items()
        if key not in ("accepted", "signed", "record_kind", "signature_reason")
    }
    expected = measurement_bytes(recorded)
    ok, reason = verify_receipt_signature(body, signature_doc)
    rebound = isinstance(measured_files, Mapping) and bool(measured_files)
    rows = recorded.get("evidence")
    if rebound and isinstance(rows, list):
        for row in rows:
            surface = row.get("surface") if isinstance(row, Mapping) else None
            digest = row.get("sha256") if isinstance(row, Mapping) else None
            file_bytes = measured_files.get(surface) if isinstance(surface, str) else None
            if not isinstance(file_bytes, bytes) or not isinstance(digest, str) or sha256_hex(file_bytes) != digest:
                rebound = False
                break
    else:
        rebound = False
    bound = ok and body == expected and rebound and _evidence_in_body(body, recorded)
    if ok and not bound:
        ok = False
        reason = "evidence_unbound"
    recorded["signed"] = bool(bound)
    recorded["accepted"] = bool(bound and recorded.get("status") == "pass")
    recorded["record_kind"] = "final" if recorded["signed"] else "intermediate"
    if not recorded["signed"]:
        reasons = list(recorded.get("reasons") or [])
        _add(reasons, reason or "unsigned")
        recorded["reasons"] = reasons
        recorded["status"] = "fail"
        recorded["accepted"] = False
    recorded["activation"] = False
    recorded["live_deploy"] = False
    recorded["carry_forward"] = False
    recorded["studies"] = "HOLD"
    return recorded


def _git_ids(record: Mapping) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    blobs = record.get("blobs")
    if isinstance(blobs, list):
        for line in blobs:
            if not isinstance(line, str):
                continue
            match = _BLOB_LINE.fullmatch(line)
            if match is None:
                continue
            found.append({"path": match.group(2), "git_blob_id": match.group(1)})
    elif isinstance(blobs, Mapping):
        for path, blob in blobs.items():
            if isinstance(path, str) and _hex40(blob):
                found.append({"path": path, "git_blob_id": blob})
    return found


def _claimed_sha256(record: Mapping) -> dict[str, str]:
    claimed: dict[str, str] = {}
    manifest = record.get("manifest")
    if isinstance(manifest, str) and _HEX64.fullmatch(manifest):
        claimed["manifest"] = manifest.lower()
    external = record.get("external_cockpit")
    if isinstance(external, str) and _HEX64.fullmatch(external):
        claimed["external_cockpit"] = external.lower()
    runs = record.get("test_runs")
    if isinstance(runs, list):
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            label = run.get("version")
            digest = run.get("sha256")
            match = _PY_LABEL.fullmatch(label) if isinstance(label, str) else None
            if match is None or not isinstance(digest, str) or _HEX64.fullmatch(digest) is None:
                continue
            claimed[f"python-3.{match.group(2)}"] = digest.lower()
    return claimed


def bind_stage_output(receipt_path: str | Path, evidence_files: Mapping[str, str] | None = None) -> dict:
    """Bind a real StageOnly receipt file. Does not deploy, push, or invent a signature.

    The sibling ``<file>.sig`` is an existing signature. Without a verifying
    signature the record stays intermediate. Git blob ids and SHA-256 claims
    stay in separate fields. ``one_byte_rejected`` and other booleans in the
    JSON are not measurements.
    """
    path = Path(receipt_path)
    body = path.read_bytes()
    record = json.loads(body)
    if not isinstance(record, Mapping):
        raise ValueError("receipt JSON object required")
    sig_path = Path(str(path) + ".sig")
    signature_reason = "unsigned"
    signed = False
    if sig_path.is_file():
        signature_doc = json.loads(sig_path.read_text(encoding="utf-8"))
        signed, signature_reason = verify_receipt_signature(body, signature_doc)
        if signed:
            signature_reason = ""
    reasons: list[str] = []
    verified: dict[str, str] = {}
    claimed = _claimed_sha256(record)
    files = evidence_files or {}
    for surface, claim in claimed.items():
        file_name = files.get(surface)
        if not isinstance(file_name, str) or not file_name:
            _add(reasons, "evidence_unverified")
            continue
        file_path = Path(file_name)
        if not file_path.is_file():
            _add(reasons, "evidence_unverified")
            continue
        actual = sha256_hex(file_path.read_bytes())
        if actual != claim:
            _add(reasons, "digest_rejected")
            continue
        verified[surface] = actual
    if signed:
        digests = [item.lower() for item in verified.values()]
        rows = record.get("evidence")
        if isinstance(rows, list):
            for row in rows:
                digest = row.get("sha256") if isinstance(row, Mapping) else None
                if isinstance(digest, str) and _HEX64.fullmatch(digest):
                    digests.append(digest.lower())
        lowered = body.lower()
        if not digests or any(item.encode("ascii") not in lowered for item in digests):
            signed = False
            signature_reason = "evidence_unbound"
    for surface in files:
        if surface not in claimed:
            _add(reasons, "evidence_unscoped")
    versions = {}
    runs = record.get("test_runs")
    if isinstance(runs, list):
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            label = run.get("version")
            match = _PY_LABEL.fullmatch(label) if isinstance(label, str) else None
            if match is None:
                continue
            key = f"python-3.{match.group(2)}"
            if key in verified:
                versions[key] = match.group(1)
    missing = [name for name, _pattern in REQUIRED_VERSIONS if name not in versions]
    if missing:
        _add(reasons, "version_not_run")
    if "free_ram_bytes" not in record:
        _add(reasons, "ram_missing")
    if "commit_available_bytes" not in record:
        _add(reasons, "commit_charge_invalid")
    if not _byte_count(record.get("peak_working_set_bytes")) or record.get("peak_working_set_bytes", 0) <= 0:
        _add(reasons, "peak_missing")
    _add(reasons, "tamper_not_rejected")
    if not signed:
        _add(reasons, signature_reason or "unsigned")
    git_ids = _git_ids(record)
    if any(len(item["git_blob_id"]) != 40 for item in git_ids):
        _add(reasons, "blob_invalid")
    status = "pass" if not reasons else "fail"
    return {
        "schema": SCHEMA,
        "status": status,
        "accepted": signed and status == "pass",
        "record_kind": "final" if signed else "intermediate",
        "signed": signed,
        "signature_reason": signature_reason,
        "reasons": reasons,
        "git_ids": git_ids,
        "sha256_claims": claimed,
        "sha256_verified": verified,
        "versions_run": versions,
        "versions_missing": missing,
        "supplied_one_byte_rejected": record.get("one_byte_rejected") is True,
        "tamper_rejected": False,
        "activation": False,
        "live_deploy": False,
        "carry_forward": False,
        "studies": "HOLD",
        "source": str(path),
    }


def _refused(reason: str) -> dict:
    return {
        "schema": SCHEMA,
        "status": "fail",
        "accepted": False,
        "record_kind": "intermediate",
        "signed": False,
        "reasons": [reason],
        "activation": False,
        "live_deploy": False,
        "carry_forward": False,
        "studies": "HOLD",
    }


_RESERVED_SCRATCH_COMPONENTS = frozenset({".agent-bridge", "wd-reboot-bundles"})


def _normalized_components(path: str) -> tuple[str, ...] | None:
    """Path parts with Win32 trailing dots and spaces removed. A tilde refuses."""
    if "~" in path:
        return None
    normalized: list[str] = []
    for part in path.replace("/", "\\").split("\\"):
        if part == "":
            continue
        cleaned = part.rstrip(" .")
        if "~" in cleaned:
            return None
        if cleaned == "":
            continue
        normalized.append(cleaned.casefold())
    return tuple(normalized)


def _reserved_scratch_component(path: str) -> bool:
    components = _normalized_components(path)
    if components is None:
        return True
    return any(part in _RESERVED_SCRATCH_COMPONENTS for part in components)


def _colon_after_drive(path: str) -> bool:
    """True when a colon appears after the drive prefix."""
    return path.replace("/", "\\").find(":", 2) != -1


def _nonplain_chain(path: str) -> bool:
    """True when the path or a parent is a reparse point, or cannot be stated."""
    current = Path(path)
    while True:
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            info = None
        except OSError:
            return True
        if info is not None and (
            stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            return True
        if current.parent == current:
            return False
        current = current.parent


def scratch_is_private(path: object) -> bool:
    """True for a caller-supplied absolute C: path that passes the name checks.

    The caller must supply a private offline directory. This is not an ACL
    assurance. A colon after the drive, a reserved path part, a short name,
    or a reparse point on the path or a parent is refused. Reserved parts are
    checked on the input and on the resolved final path.
    """
    if not isinstance(path, str) or not path or not Path(path).is_absolute():
        return False
    if _colon_after_drive(path):
        return False
    lexical = str(Path(path))
    if lexical[:2].upper() != "C:" or _colon_after_drive(lexical):
        return False
    if _reserved_scratch_component(path) or _reserved_scratch_component(lexical):
        return False
    if _nonplain_chain(path):
        return False
    try:
        final = os.path.realpath(path)
    except OSError:
        return False
    if final[:2].upper() != "C:" or _colon_after_drive(final):
        return False
    if _reserved_scratch_component(final) or _nonplain_chain(final):
        return False
    return True


def path_is_ambiguous(path: object) -> str | None:
    """Refuse a drive root, a reparse point, or a path that is not absolute."""
    if not isinstance(path, str) or not path or "~" in path:
        return "path_ambiguous"
    candidate = Path(path)
    if not candidate.is_absolute():
        return "path_ambiguous"
    if candidate.parent == candidate:
        return "path_drive_root"
    current = candidate
    while True:
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            info = None
        if info is not None:
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return "path_reparse"
        if current.parent == current:
            break
        current = current.parent
    return None


def changed_paths(repo: Path, base: str, head: str) -> list[str] | None:
    """Paths at head that differ from the trusted base. Deletions are excluded."""
    text = _git_text(repo, "diff", "--name-only", "--diff-filter=d", base, head)
    if text is None:
        return None
    if text == "":
        return []
    return text.splitlines()


def head_blobs(repo: Path, head: str, paths: list[str]) -> dict[str, str] | None:
    """Blob id at head for every changed path. A missing blob is not a subset."""
    blobs: dict[str, str] = {}
    for path in paths:
        blob = _git_text(repo, "rev-parse", f"{head}:{path}")
        if not _hex40(blob):
            return None
        blobs[path] = blob
    return blobs


def write_exclusive(path: Path, text: str) -> str | None:
    """Create a new file and write every byte. An existing output is refused."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    data = text.encode("utf-8")
    try:
        handle = os.open(path, flags)
    except FileExistsError:
        return "output_not_exclusive"
    try:
        view = memoryview(data)
        while len(view):
            written = os.write(handle, view)
            if written <= 0:
                return "write_incomplete"
            view = view[written:]
    finally:
        os.close(handle)
    return None


def _git_text(repo: Path, *args: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _intermediate(reason: str, receipt: Mapping | None = None) -> dict:
    """An unverified measurement is not signed and not accepted."""
    reasons = [reason]
    if isinstance(receipt, Mapping):
        for code in receipt.get("reasons") or []:
            if isinstance(code, str):
                _add(reasons, code)
    return {
        "schema": SCHEMA,
        "status": "fail",
        "accepted": False,
        "record_kind": "intermediate",
        "signed": False,
        "reasons": reasons,
        "activation": False,
        "live_deploy": False,
        "carry_forward": False,
        "studies": "HOLD",
    }


def validate_offline_evidence(payload: Mapping) -> dict:
    """Verify a stage directory against an existing signed receipt.

    This does not create a signature, deploy, or push. Host and version
    measurements that are not present stay intermediate.
    """
    if not isinstance(payload, Mapping) or payload.get("live_deploy") is True or payload.get("allow_live_deploy") is True:
        return _refused("live_refused")
    scratch = payload.get("scratch_root")
    ambiguous = path_is_ambiguous(scratch)
    if ambiguous is not None:
        return _refused(ambiguous)
    if not scratch_is_private(scratch):
        return _refused("scratch_refused")
    root = Path(scratch)
    repo_text = payload.get("repo")
    if path_is_ambiguous(repo_text) is not None or not isinstance(repo_text, str):
        return _intermediate("git_unverified")
    repo = Path(repo_text)
    receipt_path = _under_scratch(root, payload.get("receipt_path"))
    if receipt_path is None:
        return _intermediate("receipt_missing")
    try:
        record = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _intermediate("receipt_missing")
    if not isinstance(record, dict):
        return _intermediate("receipt_missing")
    signature = record.get("ephemeral_signature")
    if not isinstance(signature, Mapping):
        return _intermediate("signature_unverifiable", record)
    for name, _pattern in REQUIRED_VERSIONS:
        log_path = _under_scratch(root, str(root / f"{name}.log"))
        if log_path is None:
            return _intermediate("versions_missing", record)
        log_bytes = log_path.read_bytes()
        if b"FAIL" in log_bytes or b"PASS" not in log_bytes:
            return _intermediate("log_failed", record)
        versions = record.get("versions_run")
        claimed = versions.get(name) if isinstance(versions, Mapping) else None
        if not isinstance(claimed, str) or claimed.encode("ascii") not in log_bytes:
            return _intermediate("version_unverified", record)
    expected = {
        "HEAD": payload.get("expected_head"),
        "base": payload.get("expected_base"),
        "tree": payload.get("expected_tree"),
    }
    if any(not _hex40(value) for value in expected.values()):
        return _intermediate("git_unverified", record)
    head = _git_text(repo, "rev-parse", "HEAD")
    base = _git_text(repo, "rev-parse", "--verify", str(expected["base"]) + "^{commit}")
    tree = _git_text(repo, "rev-parse", "HEAD^{tree}")
    porcelain = _git_text(repo, "status", "--porcelain")
    if head != expected["HEAD"] or base != expected["base"] or tree != expected["tree"] or porcelain not in ("",):
        return _intermediate("git_unverified", record)
    if record.get("commit") != expected["HEAD"] or record.get("base") != expected["base"] or record.get("dirty") is not False:
        return _intermediate("git_unverified", record)
    blobs = record.get("blobs")
    if not isinstance(blobs, Mapping) or not blobs:
        return _intermediate("git_unverified", record)
    for relative, blob in blobs.items():
        if not isinstance(relative, str) or not _hex40(blob):
            return _intermediate("git_unverified", record)
        if _git_text(repo, "rev-parse", "HEAD:" + relative) != blob:
            return _intermediate("git_unverified", record)
    names = {
        "manifest": "deployment-manifest.json",
        "launcher": "start-wd-all.ps1",
        "external": "external.bin",
    }
    measured: dict[str, bytes] = {}
    for surface, name in names.items():
        located = _under_scratch(root, str(root / name))
        if located is None:
            return _intermediate("scope_missing", record)
        measured[surface] = located.read_bytes()
    try:
        manifest = json.loads(measured["manifest"].decode("utf-8"))
        manifest_pin = manifest["files"][names["launcher"]]
        source_commit = manifest["source_commit"]
    except (UnicodeError, json.JSONDecodeError, KeyError, TypeError):
        return _intermediate("scope_missing", record)
    if not isinstance(source_commit, str) or source_commit != expected["HEAD"]:
        return _intermediate("manifest_source", record)
    launcher_digest = None
    evidence = record.get("evidence")
    if isinstance(evidence, list):
        for row in evidence:
            if isinstance(row, Mapping) and row.get("surface") == "launcher":
                launcher_digest = row.get("sha256")
    if not isinstance(manifest_pin, str) or not isinstance(launcher_digest, str):
        return _intermediate("scope_missing", record)
    changed = changed_paths(repo, str(expected["base"]), str(expected["HEAD"]))
    if changed is None or set(changed) != set(blobs):
        return _intermediate("blobs_subset", record)
    launcher_bytes = measured["launcher"]
    launcher_hash = sha256_hex(launcher_bytes)
    if (
        not one_byte_hashes_change(launcher_bytes)
        or launcher_hash != manifest_pin.lower()
        or launcher_hash != launcher_digest.lower()
    ):
        return _intermediate("tamper_not_rejected", record)
    output = payload.get("output_path")
    destination = None
    if isinstance(output, str) and output:
        destination = Path(output)
        if (_colon_after_drive(output) or not destination.name
                or destination.name.endswith((" ", "."))
                or not scratch_is_private(output)):
            return _intermediate("path_ambiguous", record)
        parent = destination.parent
        parent_text = str(parent)
        if path_is_ambiguous(parent_text) is not None or not scratch_is_private(parent_text):
            return _intermediate("path_ambiguous", record)
        resolved_parent = parent.resolve()
        resolved_root = root.resolve()
        if resolved_parent != resolved_root and resolved_root not in resolved_parent.parents:
            return _intermediate("path_ambiguous", record)
        if destination.exists() or destination.is_symlink():
            return _intermediate("output_not_exclusive", record)
    body = measurement_bytes(record)
    result = attach_verified_signature(record, body, signature, measured)
    result["live_deploy"] = False
    if destination is None or result.get("accepted") is not True:
        return result
    problem = write_exclusive(destination, json.dumps(result))
    if problem is not None:
        return _intermediate(problem, result)
    return result


def _under_scratch(root: Path, path: object) -> Path | None:
    if not isinstance(path, str) or not path:
        return None
    candidate = Path(path)
    if not candidate.is_absolute():
        return None
    resolved_root = root.resolve()
    resolved = candidate.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return None
    if not resolved.is_file():
        return None
    return resolved


def one_byte_hashes_change(data: bytes) -> bool:
    """True when flipping one byte changes both the SHA-256 and the git blob id."""
    if not data:
        return False
    altered = bytearray(data)
    altered[0] ^= 0x01
    altered_bytes = bytes(altered)
    return sha256_hex(data) != sha256_hex(altered_bytes) and one_byte_change_rejected(data)


def ephemeral_signature(body: bytes) -> dict | None:
    """Sign with a key that exists only for this call. No private key is returned."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    except ImportError:
        return None
    key = ec.generate_private_key(ec.SECP256R1())
    try:
        der = key.sign(body, ec.ECDSA(hashes.SHA256()))
        raw_r, raw_s = decode_dss_signature(der)
        public = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    finally:
        del key
    return {
        "scope": "local rehearsal only, ephemeral key, no operator identity",
        "algorithm": _SIGNATURE_ALGORITHM,
        "public_spki": base64.b64encode(public).decode("ascii"),
        "signature": base64.b64encode(raw_r.to_bytes(32, "big") + raw_s.to_bytes(32, "big")).decode("ascii"),
        "receipt_sha256": sha256_hex(body),
    }


# No executable path is compiled into this module. The caller supplies a pin
# document and the SHA-256 of that document. The document and every named
# binary are hashed before any interpreter or shell process starts. Python
# identity probes use -I. Shells are absolute paths from the pin. Windows
# PowerShell must be the System32 binary. There is no bare name and no PATH fallback.
_PIN_SCHEMA = "wd.stage-interpreter-pin.v1"
_PYTHON_NAMES = ("python-3.11", "python-3.12", "python-3.13")
_SHELL_NAMES = ("powershell-5.1", "powershell-7")
_PYTHON_VERSION_ARGS = ("-V",)
_PYTHON_IDENTITY_ARGS = ("-I", "-c", "import sys; print(sys.executable)")
_SHELL_VERSION_ARGS = ("-NoProfile", "-NonInteractive", "-Command", "$PSVersionTable.PSVersion.ToString()")
_SYSTEM32_POWERSHELL_SUFFIX = os.path.normcase(r"\System32\WindowsPowerShell\v1.0\powershell.exe")


def _pinned_file(entry: object) -> tuple[str, str] | None:
    """Hash one absolute file from a pin entry. Nothing is executed."""
    if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
        return None
    raw_path = entry.get("path")
    digest = entry.get("sha256")
    if not isinstance(digest, str) or _HEX64.fullmatch(digest) is None:
        return None
    if path_is_ambiguous(raw_path) is not None or not isinstance(raw_path, str):
        return None
    binary = Path(raw_path)
    if binary.is_symlink() or not binary.is_file():
        return None
    try:
        file_digest = sha256_hex(binary.read_bytes())
    except OSError:
        return None
    if file_digest != digest.lower():
        return None
    return str(binary), digest.lower()


def _is_system32_powershell(path: str) -> bool:
    return os.path.normcase(os.path.abspath(path)).endswith(_SYSTEM32_POWERSHELL_SUFFIX)


def load_interpreter_pin(path: object, expected_sha256: object) -> dict | None:
    """Hash the pin document and each absolute binary before any process.

    A mismatch, a missing file, a symlink, a short name, or an unexpected
    shape returns None. Nothing is executed.
    """
    if not isinstance(expected_sha256, str) or _HEX64.fullmatch(expected_sha256) is None:
        return None
    if path_is_ambiguous(path) is not None or not isinstance(path, str):
        return None
    document_path = Path(path)
    if document_path.is_symlink() or not document_path.is_file():
        return None
    try:
        data = document_path.read_bytes()
    except OSError:
        return None
    if sha256_hex(data) != expected_sha256.lower():
        return None
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict) or set(document) != {"schema", "interpreters", "shells", "signer"}:
        return None
    if document.get("schema") != _PIN_SCHEMA:
        return None
    interpreters = document.get("interpreters")
    shells = document.get("shells")
    if not isinstance(interpreters, dict) or set(interpreters) != set(_PYTHON_NAMES):
        return None
    if not isinstance(shells, dict) or set(shells) != set(_SHELL_NAMES):
        return None
    pinned_interpreters: dict[str, tuple[str, str]] = {}
    for name in _PYTHON_NAMES:
        pinned = _pinned_file(interpreters[name])
        if pinned is None:
            return None
        pinned_interpreters[name] = pinned
    pinned_shells: dict[str, tuple[str, str]] = {}
    for name in _SHELL_NAMES:
        pinned = _pinned_file(shells[name])
        if pinned is None:
            return None
        pinned_shells[name] = pinned
    if not _is_system32_powershell(pinned_shells["powershell-5.1"][0]):
        return None
    signer = _pinned_file(document.get("signer"))
    if signer is None:
        return None
    return {"interpreters": pinned_interpreters, "shells": pinned_shells, "signer": signer}


def provenance_commands(pins: Mapping) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Fixed commands for the pinned binaries. No bare executable names."""
    interpreters = pins["interpreters"]
    shells = pins["shells"]
    commands = [
        (name, (interpreters[name][0],) + _PYTHON_VERSION_ARGS)
        for name in _PYTHON_NAMES
    ]
    commands.extend(
        (name, (shells[name][0],) + _SHELL_VERSION_ARGS)
        for name in _SHELL_NAMES
    )
    return tuple(commands)


def _version_from_output(name: str, text: str) -> str | None:
    pattern = dict(REQUIRED_VERSIONS).get(name)
    if pattern is None:
        return None
    stripped = text.strip()
    labeled = _PY_LABEL.fullmatch(stripped)
    if labeled and pattern.fullmatch(labeled.group(1)):
        return labeled.group(1)
    if pattern.fullmatch(stripped):
        return stripped
    return None


def _run_fixed(executable: str, args: tuple[str, ...]) -> str | None:
    """Run one fixed argument list. The caller cannot add arguments."""
    try:
        proc = subprocess.run([executable, *args], capture_output=True, text=True, check=False)
    except (OSError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _same_executable(left: str, right: str) -> bool:
    if not isinstance(left, str) or not isinstance(right, str) or not left or not right:
        return False
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _python_binary_ok(name: str, command: tuple[str, ...], interpreters: Mapping[str, tuple[str, str]]) -> bool:
    """Version command, file hash, and an isolated identity probe must match."""
    expected_path, expected_digest = interpreters[name]
    if command != (expected_path,) + _PYTHON_VERSION_ARGS:
        return False
    candidate = Path(expected_path)
    if candidate.is_symlink() or not candidate.is_file():
        return False
    try:
        digest = sha256_hex(candidate.read_bytes())
    except OSError:
        return False
    if digest != expected_digest:
        return False
    identity = _run_fixed(expected_path, _PYTHON_IDENTITY_ARGS)
    if identity is None:
        return False
    return _same_executable(identity.strip(), expected_path)


def bind_provenance(pins: Mapping):
    """Return a runner that accepts only the fixed commands for these pins."""
    commands = provenance_commands(pins)
    allowed = dict(commands)
    interpreters = pins["interpreters"]
    shells = pins["shells"]

    def runner(name: str, command: tuple[str, ...]) -> str | None:
        if command != allowed.get(name):
            return None
        if name in interpreters and not _python_binary_ok(name, command, interpreters):
            return None
        if name in shells:
            expected_path, expected_digest = shells[name]
            candidate = Path(expected_path)
            try:
                digest = sha256_hex(candidate.read_bytes())
            except OSError:
                return None
            if digest != expected_digest or candidate.is_symlink():
                return None
        return _run_fixed(command[0], command[1:])

    runner.commands = commands  # type: ignore[attr-defined]
    return runner


def _run_provenance(name: str, command: tuple[str, ...]) -> str | None:
    """Refuse every command until bind_provenance has a verified pin.

    Calling this function does not consult PATH, the py launcher, or the
    environment, and it does not start a process.
    """
    del name, command
    return None


_INJECTED_COMMANDS = tuple(
    (name, ("pinned-by-caller",) + _PYTHON_VERSION_ARGS) for name in _PYTHON_NAMES
) + tuple(
    (name, ("pinned-by-caller",) + _SHELL_VERSION_ARGS) for name in _SHELL_NAMES
)


def capture_provenance(root: Path, runner) -> dict[str, str] | None:
    """Write one PASS log per interpreter from that program's own stdout."""
    found: dict[str, str] = {}
    commands = getattr(runner, "commands", _INJECTED_COMMANDS)
    for name, command in commands:
        text = runner(name, command)
        if not isinstance(text, str):
            return None
        version = _version_from_output(name, text)
        if version is None:
            return None
        problem = write_exclusive(root / f"{name}.log", f"PASS {name} {version}\n")
        if problem is not None:
            return None
        found[name] = version
    return found


def execute_disposable_stage(payload: Mapping) -> dict:
    """Sign one measured rehearsal and accept it only through the offline validator.

    The caller does not choose the blob set or the version strings. Blobs are
    every path that differs from the trusted base. Version text comes from the
    interpreter stdout. This function does not call the signature verifier.
    The default runner hashes the caller-supplied pin before git or an
    interpreter starts.
    """
    if not isinstance(payload, Mapping) or payload.get("live_deploy") is True or payload.get("allow_live_deploy") is True:
        return _refused("live_refused")
    scratch = payload.get("scratch_root")
    ambiguous = path_is_ambiguous(scratch)
    if ambiguous is not None:
        return _refused(ambiguous)
    if not scratch_is_private(scratch):
        return _refused("scratch_refused")
    runner = payload.get("provenance_runner", _run_provenance)
    if not callable(runner):
        return _intermediate("versions_missing")
    if runner is _run_provenance:
        pins = load_interpreter_pin(
            payload.get("interpreter_pin_path"),
            payload.get("interpreter_pin_sha256"),
        )
        if pins is None:
            return _intermediate("version_unverified")
        if not _same_executable(sys.executable, pins["signer"][0]):
            return _intermediate("signer_unpinned")
        if not sys.flags.ignore_environment or not sys.flags.no_user_site:
            return _intermediate("signer_ambient")
        runner = bind_provenance(pins)
    root = Path(scratch)
    repo_text = payload.get("repo")
    if not isinstance(repo_text, str) or path_is_ambiguous(repo_text) is not None:
        return _intermediate("git_unverified")
    repo = Path(repo_text)
    expected_head = payload.get("expected_head")
    expected_base = payload.get("expected_base")
    if not _hex40(expected_head) or not _hex40(expected_base):
        return _intermediate("git_unverified")
    head = _git_text(repo, "rev-parse", "HEAD")
    base = _git_text(repo, "rev-parse", "--verify", str(expected_base) + "^{commit}")
    tree = _git_text(repo, "rev-parse", "HEAD^{tree}")
    porcelain = _git_text(repo, "status", "--porcelain")
    if head != expected_head or base != expected_base or not _hex40(tree) or porcelain not in ("",):
        return _intermediate("git_unverified")
    paths = changed_paths(repo, str(expected_base), str(head))
    blobs = None if paths is None else head_blobs(repo, str(head), paths)
    if not blobs:
        return _intermediate("blobs_subset")
    names = {
        "manifest": "deployment-manifest.json",
        "launcher": "start-wd-all.ps1",
        "external": "external.bin",
    }
    bodies: dict[str, bytes] = {}
    for surface, name in names.items():
        located = _under_scratch(root, str(root / name))
        if located is None:
            return _intermediate("scope_missing")
        bodies[surface] = located.read_bytes()
    if not one_byte_hashes_change(bodies["launcher"]) or not one_byte_hashes_change(bodies["external"]):
        return _intermediate("tamper_not_rejected")
    try:
        manifest = json.loads(bodies["manifest"].decode("utf-8"))
        pin = manifest["files"][names["launcher"]]
        source_commit = manifest["source_commit"]
    except (UnicodeError, json.JSONDecodeError, KeyError, TypeError):
        return _intermediate("scope_missing")
    if not isinstance(source_commit, str) or source_commit != head:
        return _intermediate("manifest_source")
    if not isinstance(pin, str) or sha256_hex(bodies["launcher"]) != pin.lower():
        return _intermediate("tamper_not_rejected")
    versions = capture_provenance(root, runner)
    if versions is None:
        return _intermediate("version_unverified")
    evidence = [
        {"surface": surface, "sha256": sha256_hex(body), "body": body}
        for surface, body in bodies.items()
    ]
    receipt = build_stage_receipt(
        commit=head,
        base=expected_base,
        dirty=False,
        blobs={surface: git_blob_id(body) for surface, body in bodies.items()},
        versions_run=versions,
        free_ram_bytes=payload.get("free_ram_bytes"),
        commit_available_bytes=payload.get("commit_available_bytes"),
        peak_working_set_bytes=payload.get("peak_working_set_bytes"),
        evidence=evidence,
    )
    receipt["blobs"] = blobs
    if receipt["reasons"]:
        receipt["status"] = "fail"
        receipt["accepted"] = False
        receipt["signed"] = False
        receipt["record_kind"] = "intermediate"
        return receipt
    signature = ephemeral_signature(measurement_bytes(receipt))
    if signature is None:
        _add(receipt["reasons"], "signature_unverifiable")
        receipt["status"] = "fail"
        receipt["accepted"] = False
        receipt["signed"] = False
        receipt["record_kind"] = "intermediate"
        return receipt
    stored = dict(receipt)
    stored["ephemeral_signature"] = {
        key: value for key, value in signature.items() if key != "private_key"
    }
    problem = write_exclusive(root / "stage-receipt.json", json.dumps(stored))
    if problem is not None:
        return _intermediate(problem, receipt)
    return validate_offline_evidence(
        {
            "scratch_root": str(root),
            "repo": str(repo),
            "receipt_path": str(root / "stage-receipt.json"),
            "output_path": payload.get("output_path"),
            "expected_head": head,
            "expected_base": expected_base,
            "expected_tree": tree,
            "live_deploy": False,
        }
    )


def run_disposable_stage(payload: Mapping) -> dict:
    """Check caller-supplied files without signing or accepting them.

    A payload that names a repo is executed and then accepted only by
    validate_offline_evidence. This function no longer signs.
    """
    if not isinstance(payload, Mapping) or payload.get("live_deploy") is True or payload.get("allow_live_deploy") is True:
        return _refused("live_refused")
    scratch = payload.get("scratch_root")
    ambiguous = path_is_ambiguous(scratch)
    if ambiguous is not None:
        return _refused(ambiguous)
    if not scratch_is_private(scratch):
        return _refused("scratch_refused")
    if isinstance(payload.get("repo"), str):
        return execute_disposable_stage(payload)
    root = Path(scratch)
    reasons: list[str] = []
    if payload.get("on_main") is not True:
        _add(reasons, "not_on_main")
    files = payload.get("files")
    if not isinstance(files, Mapping):
        files = {}
    bodies: dict[str, bytes] = {}
    for surface in ("manifest", "launcher", "external"):
        located = _under_scratch(root, files.get(surface))
        if located is None:
            _add(reasons, "scope_missing")
            continue
        bodies[surface] = located.read_bytes()
    pins = payload.get("pins") if isinstance(payload.get("pins"), Mapping) else {}
    for surface in ("manifest", "external"):
        expected = pins.get(surface)
        if surface not in bodies:
            continue
        if not isinstance(expected, str) or _HEX64.fullmatch(expected) is None or sha256_hex(bodies[surface]) != expected.lower():
            _add(reasons, "digest_rejected")
    if "launcher" in bodies and not one_byte_hashes_change(bodies["launcher"]):
        _add(reasons, "tamper_not_rejected")
    versions = payload.get("versions")
    if not isinstance(versions, Mapping):
        versions = {}
        _add(reasons, "versions_missing")
    logs = payload.get("logs") if isinstance(payload.get("logs"), Mapping) else {}
    for name, _pattern in REQUIRED_VERSIONS:
        if versions.get(name) in (None, ""):
            continue
        located = _under_scratch(root, logs.get(name))
        if located is None:
            _add(reasons, "scope_missing")
            continue
        bodies[f"log:{name}"] = located.read_bytes()
    evidence = [
        {"surface": surface, "sha256": sha256_hex(body), "body": body}
        for surface, body in bodies.items()
    ]
    receipt = build_stage_receipt(
        commit=payload.get("commit"),
        base=payload.get("base"),
        dirty=payload.get("dirty"),
        blobs={surface: git_blob_id(body) for surface, body in bodies.items()},
        versions_run=versions,
        free_ram_bytes=payload.get("free_ram_bytes"),
        commit_available_bytes=payload.get("commit_available_bytes"),
        peak_working_set_bytes=payload.get("peak_working_set_bytes"),
        evidence=evidence,
    )
    for reason in reasons:
        _add(receipt["reasons"], reason)
    if receipt["reasons"]:
        receipt["status"] = "fail"
        receipt["accepted"] = False
        receipt["signed"] = False
        receipt["record_kind"] = "intermediate"
        receipt["digest_ok"] = False
        return receipt
    receipt["status"] = "fail"
    receipt["accepted"] = False
    receipt["signed"] = False
    receipt["record_kind"] = "intermediate"
    _add(receipt["reasons"], "unsigned")
    return receipt


def main(argv: list[str] | None = None) -> int:
    """Validate stdin, or execute one disposable measurement when asked.

    ``--execute`` signs the measured receipt and returns the validator result.
    Any other argument is refused. This does not deploy.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    payload = json.load(sys.stdin)
    if args == ["--execute"]:
        json.dump(execute_disposable_stage(payload), sys.stdout)
        return 0
    if args:
        return 2
    json.dump(validate_offline_evidence(payload), sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
