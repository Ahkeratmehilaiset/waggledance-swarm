# SPDX-License-Identifier: BUSL-1.1
"""Inert disposable StageOnly executor. No deploy and no live installer."""
from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.wd_stage_receipt import (  # noqa: E402
    RAM_FLOOR_BYTES,
    _PYTHON_IDENTITY_ARGS,
    _run_provenance,
    attach_verified_signature,
    bind_provenance,
    ephemeral_signature,
    execute_disposable_stage,
    load_interpreter_pin,
    measurement_bytes,
    provenance_commands,
    run_disposable_stage,
    scratch_is_private,
    sha256_hex,
    validate_offline_evidence,
    write_exclusive,
)

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="StageOnly runner is Windows-only",
)

COMMIT = "9961be3dc783c82223402124d7a8376d191e2d87"
BASE = "a54a766cdfbb3ffb86b032a9a2932f7c138fdcd7"
RUNNER = Path(__file__).resolve().parents[2] / "tools" / "Invoke-WdStageReceipt.ps1"


def _verifier_present() -> bool:
    return ephemeral_signature(b"measured") is not None


def _isolated_verifier(python: str) -> bool:
    """True when that interpreter can verify without its user site or environment."""
    probe = subprocess.run(
        [python, "-E", "-s", "-c", "import cryptography"],
        check=False,
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0


def _placeholder_signature(body: bytes) -> dict:
    """A signature-shaped object. It is not a verifier and must not be accepted."""
    return {
        "scope": "local rehearsal only, ephemeral key, no operator identity",
        "algorithm": "ECDSA-P256-SHA256-P1363",
        "public_spki": "AA==",
        "signature": "AA==",
        "receipt_sha256": sha256_hex(body),
    }


def _signature_for_fixture(body: bytes) -> dict:
    signature = ephemeral_signature(body)
    if signature is None:
        return _placeholder_signature(body)
    return signature


def _is_plain_file(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if getattr(info, "st_file_attributes", 0) & 0x400:
        return False
    return info.st_size > 0


@functools.lru_cache(maxsize=1)
def _pwsh() -> str:
    """Return a plain pwsh.exe. Windows without one fails; other hosts skip."""
    candidates = [Path(r"C:\Program Files\PowerShell\7\pwsh.exe")]
    found = shutil.which("pwsh")
    if found:
        probe = subprocess.run(
            [found, "-NoProfile", "-NonInteractive", "-Command", "(Get-Process -Id $PID).Path"],
            check=False,
            capture_output=True,
            text=True,
        )
        reported = probe.stdout.strip().strip('"')
        if reported:
            candidates.insert(0, Path(reported))
        candidates.append(Path(found))
    for candidate in candidates:
        if _is_plain_file(candidate):
            return str(candidate)
    if sys.platform == "win32":
        pytest.fail("a plain pwsh.exe is required to run the StageOnly wrapper")
    pytest.skip("pwsh is absent, so the Windows wrapper process checks are not run")


def _plain_signer() -> Path:
    """A python.exe that is a real file, so a synthetic pin can hash it."""
    candidates = [Path(sys.executable)]
    found = shutil.which("python")
    if found:
        candidates.append(Path(found))
    if _LOCAL_PIN.is_file():
        try:
            document = json.loads(_LOCAL_PIN.read_text(encoding="utf-8"))
            candidates.append(Path(document["signer"]["path"]))
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError):
            pass
    for candidate in candidates:
        if _is_plain_file(candidate):
            return candidate
    pytest.fail("a plain signer python.exe is required")


def _reparse(link: Path, target: Path) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
            text=True,
        )
        return
    link.symlink_to(target, target_is_directory=True)


def _scratch(tmp_path: Path, name: str = "scratch") -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


def _files(root: Path, *, external: bytes = b"external-pin\n", launcher: bytes = b"start-all\n") -> dict:
    manifest = b"manifest-v1\n"
    paths = {
        "manifest": root / "deployment-manifest.json",
        "launcher": root / "start-wd-all.ps1",
        "external": root / "external.bin",
    }
    paths["manifest"].write_bytes(manifest)
    paths["launcher"].write_bytes(launcher)
    paths["external"].write_bytes(external)
    logs = {}
    versions = {
        "python-3.11": "3.11.18",
        "python-3.12": "3.12.16",
        "python-3.13": "3.13.7",
        "powershell-5.1": "5.1.26100.7309",
        "powershell-7": "7.7.1",
    }
    for name, version in versions.items():
        log = root / f"{name}.log"
        log.write_bytes(f"{name} {version}\n".encode("ascii"))
        logs[name] = str(log)
    return {
        "commit": COMMIT,
        "base": BASE,
        "dirty": False,
        "on_main": True,
        "live_deploy": False,
        "scratch_root": str(root),
        "free_ram_bytes": RAM_FLOOR_BYTES,
        "commit_available_bytes": RAM_FLOOR_BYTES,
        "peak_working_set_bytes": 153411584,
        "versions": versions,
        "files": {name: str(path) for name, path in paths.items()},
        "logs": logs,
        "pins": {
            "manifest": sha256_hex(manifest),
            "external": sha256_hex(external),
        },
    }


def test_private_scratch_rejects_live_and_off_drive(tmp_path):
    assert scratch_is_private(str(tmp_path)) is True
    assert scratch_is_private(r"D:\scratch") is False
    assert scratch_is_private(r"C:\fake\wd-reboot-bundles\stage") is False
    assert scratch_is_private(r"C:\fake\.agent-bridge\spool") is False
    assert scratch_is_private(r"C:\fake\WD-REB~1\x") is False
    assert scratch_is_private(r"C:\fake\AGENT-~1\spool") is False
    assert scratch_is_private(r"C:\fake\.agent-bridge") is False
    assert scratch_is_private(r"C:\fake\.agent-bridge\\") is False
    assert scratch_is_private("C:/fake/.agent-bridge") is False
    assert scratch_is_private(r"C:\fake\.AGENT-BRIDGE.\spool") is False
    assert scratch_is_private(r"C:\fake\.agent-bridge \spool") is False
    assert scratch_is_private(r"C:\fake\wd-reboot-bundles") is False
    assert scratch_is_private(r"C:\fake\wd-reboot-bundles.\stage") is False
    assert scratch_is_private(r"C:\ok\stage") is True
    assert scratch_is_private("C:\\") is True
    assert scratch_is_private(r"C:\fake\stage::$INDEX_ALLOCATION\bin") is False
    assert scratch_is_private(r"C:\fake\stage:$I30:\bin") is False
    plain = tmp_path / "plain-stage"
    assert scratch_is_private(str(plain)) is True
    target = tmp_path / "store" / ".agent-bridge"
    target.mkdir(parents=True)
    link = tmp_path / "alias"
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert created.returncode == 0, created.stderr
    assert scratch_is_private(str(target)) is False
    assert scratch_is_private(str(link)) is False
    assert scratch_is_private(str(link / "spool")) is False


def test_wrapper_refuses_reserved_scratch_aliases(tmp_path):
    payload = tmp_path / "payload.json"
    payload.write_text("{}", encoding="utf-8")
    aliases = (
        r"C:\fake\.agent-bridge",
        r"C:\fake\.agent-bridge\\",
        "C:/fake/.agent-bridge",
        r"C:\fake\.AGENT-BRIDGE.\spool",
        r"C:\fake\.agent-bridge \spool",
        r"C:\fake\wd-reboot-bundles.",
        r"C:\fake\WD-REB~1\x",
        r"C:\fake\stage::$INDEX_ALLOCATION\bin",
        r"C:\fake\stage:$I30:\bin",
    )
    for scratch in aliases:
        completed = subprocess.run(
            [
                _pwsh(), "-NoProfile", "-File", str(RUNNER),
                "-ScratchRoot", scratch,
                "-PayloadPath", str(payload),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert completed.returncode != 0, scratch
        assert "scratch_refused" in completed.stderr, scratch
    target = tmp_path / "store" / ".agent-bridge"
    target.mkdir(parents=True)
    link = tmp_path / "alias"
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert created.returncode == 0, created.stderr
    for scratch in (str(link), str(link / "spool"), str(target)):
        completed = subprocess.run(
            [
                _pwsh(), "-NoProfile", "-File", str(RUNNER),
                "-ScratchRoot", scratch,
                "-PayloadPath", str(payload),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert completed.returncode != 0, scratch
        assert "scratch_refused" in completed.stderr, scratch
    plain = tmp_path / "plain-stage"
    accepted = subprocess.run(
        [
            _pwsh(), "-NoProfile", "-File", str(RUNNER),
            "-ScratchRoot", str(plain),
            "-PayloadPath", str(payload),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert "scratch_refused" not in accepted.stderr


def test_inert_rehearsal_stays_unsigned_without_a_repo(tmp_path):
    receipt = run_disposable_stage(_files(_scratch(tmp_path)))
    assert receipt["accepted"] is False
    assert receipt["signed"] is False
    assert receipt["record_kind"] == "intermediate"
    assert "unsigned" in receipt["reasons"]
    assert "ephemeral_signature" not in receipt
    assert receipt["activation"] is False
    assert receipt["live_deploy"] is False
    assert receipt["carry_forward"] is False
    assert receipt["studies"] == "HOLD"


def test_missing_runner_stays_intermediate(tmp_path):
    payload = _files(_scratch(tmp_path))
    payload["versions"]["python-3.11"] = None
    payload["logs"].pop("python-3.11")
    receipt = run_disposable_stage(payload)
    assert receipt["status"] == "fail"
    assert receipt["accepted"] is False
    assert receipt["record_kind"] == "intermediate"
    assert receipt["signed"] is False
    assert "python-3.11" in receipt["versions_missing"]
    assert "version_not_run" in receipt["reasons"]


def test_exhausted_host_dirty_tree_and_pin_mismatch_fail(tmp_path):
    low = _files(_scratch(tmp_path, "low"))
    low["free_ram_bytes"] = 1
    low["commit_available_bytes"] = 1
    refused = run_disposable_stage(low)
    assert "ram_below_floor" in refused["reasons"]
    assert "commit_below_floor" in refused["reasons"]
    dirty = _files(_scratch(tmp_path, "dirty"))
    dirty["dirty"] = True
    assert "dirty_worktree" in run_disposable_stage(dirty)["reasons"]
    mismatch = _files(_scratch(tmp_path, "pin"))
    mismatch["pins"]["external"] = "ab" * 32
    assert "digest_rejected" in run_disposable_stage(mismatch)["reasons"]


def test_one_byte_launcher_refusal_and_off_main(tmp_path):
    empty = _files(_scratch(tmp_path, "empty"), launcher=b"")
    receipt = run_disposable_stage(empty)
    assert receipt["status"] == "fail"
    assert "tamper_not_rejected" in receipt["reasons"]
    off = _files(_scratch(tmp_path, "off"))
    off["on_main"] = False
    assert "not_on_main" in run_disposable_stage(off)["reasons"]
    assert run_disposable_stage({"live_deploy": True, "scratch_root": str(tmp_path)})["reasons"] == ["live_refused"]


def _provenance(name, command):
    del command
    versions = {
        "python-3.11": "3.11.18",
        "python-3.12": "3.12.16",
        "python-3.13": "3.13.7",
        "powershell-5.1": "5.1.26100.7309",
        "powershell-7": "7.7.1",
    }
    version = versions[name]
    if name.startswith("python"):
        return f"Python {version}\n"
    return version + "\n"


def _measured_payload(tmp_path: Path) -> dict:
    root = _scratch(tmp_path, "measured")
    repo = tmp_path / "measured-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "stage@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "stage"], check=True)
    tracked = repo / "tracked.txt"
    tracked.write_bytes(b"base\n")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True, text=True)
    base = _git(repo, "rev-parse", "HEAD")
    tracked.write_bytes(b"head\n")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True, text=True)
    launcher = b"start-all\n"
    external = b"external-pin\n"
    pin = sha256_hex(launcher)
    head = _git(repo, "rev-parse", "HEAD")
    manifest = _manifest_bytes(pin, head)
    (root / "deployment-manifest.json").write_bytes(manifest)
    (root / "start-wd-all.ps1").write_bytes(launcher)
    (root / "external.bin").write_bytes(external)
    return {
        "scratch_root": str(root),
        "repo": str(repo),
        "expected_head": head,
        "expected_base": base,
        "free_ram_bytes": RAM_FLOOR_BYTES,
        "commit_available_bytes": RAM_FLOOR_BYTES,
        "peak_working_set_bytes": 153411584,
        "live_deploy": False,
        "provenance_runner": _provenance,
    }


def test_missing_verifier_does_not_accept(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.wd_stage_receipt.ephemeral_signature", lambda body: None)
    receipt = execute_disposable_stage(_measured_payload(tmp_path))
    assert receipt["accepted"] is False
    assert receipt["record_kind"] == "intermediate"
    assert "signature_unverifiable" in receipt["reasons"]
    assert ephemeral_signature(b"measured") is None or isinstance(ephemeral_signature(b"measured"), dict)


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _offline_stage(tmp_path: Path, name: str = "scratch") -> tuple[dict, dict, bytes]:
    """A clean local git repo plus a signed receipt over a private scratch."""
    root = _scratch(tmp_path, name)
    repo = tmp_path / f"{name}-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "stage@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "stage"], check=True)
    tracked = repo / "tracked.txt"
    tracked.write_bytes(b"base\n")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True, text=True)
    base = _git(repo, "rev-parse", "HEAD")
    tracked.write_bytes(b"head\n")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True, text=True)
    launcher = b"start-all\n"
    external = b"external-pin\n"
    pin = sha256_hex(launcher)
    head = _git(repo, "rev-parse", "HEAD")
    manifest = _manifest_bytes(pin, head)
    (root / "deployment-manifest.json").write_bytes(manifest)
    (root / "start-wd-all.ps1").write_bytes(launcher)
    (root / "external.bin").write_bytes(external)
    versions = {
        "python-3.11": "3.11.18",
        "python-3.12": "3.12.16",
        "python-3.13": "3.13.7",
        "powershell-5.1": "5.1.26100.7309",
        "powershell-7": "7.7.1",
    }
    for log_name, version in versions.items():
        (root / f"{log_name}.log").write_bytes(f"PASS {log_name} {version}\n".encode("ascii"))
    record = {
        "schema": "wd.stage-receipt.v2",
        "status": "pass",
        "reasons": [],
        "commit": head,
        "base": base,
        "dirty": False,
        "blobs": {"tracked.txt": _git(repo, "rev-parse", "HEAD:tracked.txt")},
        "versions_run": versions,
        "versions_missing": [],
        "free_ram_bytes": RAM_FLOOR_BYTES,
        "commit_available_bytes": RAM_FLOOR_BYTES,
        "peak_working_set_bytes": 153411584,
        "ram_floor_bytes": RAM_FLOOR_BYTES,
        "evidence": [
            {"surface": "manifest", "sha256": sha256_hex(manifest)},
            {"surface": "launcher", "sha256": pin},
            {"surface": "external", "sha256": sha256_hex(external)},
        ],
        "digest_ok": False,
        "tamper_rejected": False,
        "activation": False,
        "live_deploy": False,
        "carry_forward": False,
        "studies": "HOLD",
    }
    body = measurement_bytes(record)
    signature = _signature_for_fixture(body)
    stored = dict(record)
    stored["accepted"] = True
    stored["signed"] = True
    stored["ephemeral_signature"] = signature
    receipt = root / "receipt.json"
    receipt.write_text(json.dumps(stored), encoding="utf-8")
    payload = {
        "scratch_root": str(root),
        "repo": str(repo),
        "receipt_path": str(receipt),
        "expected_head": record["commit"],
        "expected_base": base,
        "expected_tree": _git(repo, "rev-parse", "HEAD^{tree}"),
        "live_deploy": False,
    }
    return payload, record, body


def test_offline_validator_accepts_a_clean_signed_stage_without_signing(tmp_path, monkeypatch):
    payload, record, body = _offline_stage(tmp_path)
    monkeypatch.setattr(
        "tools.wd_stage_receipt.ephemeral_signature",
        lambda _body: (_ for _ in ()).throw(AssertionError("validator must not sign")),
    )
    if payload["receipt_path"] and ephemeral_signature(body) is None:
        result = validate_offline_evidence(payload)
        assert result["accepted"] is False
        assert result["record_kind"] == "intermediate"
        assert "signature_unverifiable" in result["reasons"]
        return
    result = validate_offline_evidence(payload)
    assert result["accepted"] is True
    assert result["signed"] is True
    assert result["record_kind"] == "final"
    assert result["live_deploy"] is False
    assert result["activation"] is False
    assert result["carry_forward"] is False
    assert result["studies"] == "HOLD"
    assert result["digest_ok"] is False
    assert result["tamper_rejected"] is False
    assert record["status"] == "pass"


def test_executor_feeds_measured_receipt_through_validator(tmp_path, monkeypatch):
    signs = {"n": 0}
    checks = {"n": 0}
    real_sign = ephemeral_signature
    real_check = attach_verified_signature

    def _sign(body):
        signs["n"] += 1
        return real_sign(body)

    def _check(*args, **kwargs):
        checks["n"] += 1
        return real_check(*args, **kwargs)

    monkeypatch.setattr("tools.wd_stage_receipt.ephemeral_signature", _sign)
    monkeypatch.setattr("tools.wd_stage_receipt.attach_verified_signature", _check)
    payload = _measured_payload(tmp_path)
    if real_sign(b"measured") is None:
        result = execute_disposable_stage(payload)
        assert result["accepted"] is False
        assert checks["n"] == 0
        return
    result = execute_disposable_stage(payload)
    assert signs["n"] == 1
    assert checks["n"] == 1
    assert result["accepted"] is True
    assert result["signed"] is True
    assert result["record_kind"] == "final"
    assert result["live_deploy"] is False
    assert result["activation"] is False
    assert result["carry_forward"] is False
    assert result["studies"] == "HOLD"
    assert set(result["blobs"]) == {"tracked.txt"}


@pytest.mark.parametrize("occupied", [False, True])
def test_execute_honors_requested_final_output(tmp_path, occupied):
    payload = _measured_payload(tmp_path)
    target = Path(payload["scratch_root"]) / "verified result.json"
    payload["output_path"] = str(target)
    if occupied:
        target.write_bytes(b"existing")
    result = execute_disposable_stage(payload)
    if ephemeral_signature(b"check") is None:
        assert result["accepted"] is False
        assert "signature_unverifiable" in result["reasons"]
        assert target.read_bytes() == b"existing" if occupied else not target.exists()
        return
    if occupied:
        assert result["accepted"] is False
        assert "output_not_exclusive" in result["reasons"]
        assert target.read_bytes() == b"existing"
    else:
        assert result["accepted"] is True
        assert json.loads(target.read_text(encoding="utf-8")) == result


def test_blob_subset_is_refused(tmp_path):
    payload, record, body = _offline_stage(tmp_path, "subset")
    repo = Path(payload["repo"])
    extra = repo / "extra.txt"
    extra.write_bytes(b"extra\n")
    subprocess.run(["git", "-C", str(repo), "add", "extra.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "extra"], check=True, capture_output=True, text=True)
    head = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    manifest_path = Path(payload["scratch_root"]) / "deployment-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["source_commit"] = head
    manifest_path.write_bytes(json.dumps(manifest, sort_keys=True).encode("utf-8"))
    stored = dict(record)
    stored["commit"] = head
    stored["blobs"] = {"tracked.txt": _git(repo, "rev-parse", f"{head}:tracked.txt")}
    stored.pop("accepted", None)
    stored.pop("signed", None)
    stored.pop("ephemeral_signature", None)
    stored["ephemeral_signature"] = _signature_for_fixture(measurement_bytes(stored))
    Path(payload["receipt_path"]).write_text(json.dumps(stored), encoding="utf-8")
    payload["expected_head"] = head
    payload["expected_tree"] = tree
    result = validate_offline_evidence(payload)
    assert result["accepted"] is False
    assert result["signed"] is False
    assert "blobs_subset" in result["reasons"]
    del body


def test_mutated_launcher_is_rejected_by_the_same_verifier(tmp_path):
    payload, record, body = _offline_stage(tmp_path, "mutated")
    signature = json.loads(Path(payload["receipt_path"]).read_text(encoding="utf-8"))["ephemeral_signature"]
    launcher = Path(payload["scratch_root"]) / "start-wd-all.ps1"
    original = launcher.read_bytes()
    mutated = bytearray(original)
    mutated[0] ^= 0x01
    launcher.write_bytes(bytes(mutated))
    measured = {
        "manifest": (Path(payload["scratch_root"]) / "deployment-manifest.json").read_bytes(),
        "launcher": launcher.read_bytes(),
        "external": (Path(payload["scratch_root"]) / "external.bin").read_bytes(),
    }
    measured["launcher"] = bytes(mutated)
    direct = attach_verified_signature(record, body, signature, measured)
    result = validate_offline_evidence(payload)
    assert direct["accepted"] is False
    assert result["accepted"] is False
    assert "tamper_not_rejected" in result["reasons"]
    assert result["signed"] is False
    assert result["record_kind"] == "intermediate"
    if _verifier_present():
        assert "evidence_unbound" in direct["reasons"]
    else:
        assert "signature_unverifiable" in direct["reasons"]


def test_manifest_pin_mismatch_fails_inside_the_verifier(tmp_path):
    payload, record, body = _offline_stage(tmp_path, "pin")
    signature = json.loads(Path(payload["receipt_path"]).read_text(encoding="utf-8"))["ephemeral_signature"]
    root = Path(payload["scratch_root"])
    launcher = (root / "start-wd-all.ps1").read_bytes()
    lied = "ab" * 32
    source_commit = json.loads((root / "deployment-manifest.json").read_text(encoding="utf-8"))["source_commit"]
    manifest = _manifest_bytes(lied, source_commit)
    (root / "deployment-manifest.json").write_bytes(manifest)
    presented = {
        "manifest": manifest,
        "launcher": launcher,
        "external": (root / "external.bin").read_bytes(),
    }
    direct = attach_verified_signature(record, body, signature, presented)
    result = validate_offline_evidence(payload)
    assert sha256_hex(launcher) != lied
    assert direct["accepted"] is False
    assert result["accepted"] is False
    assert "tamper_not_rejected" in result["reasons"]
    if _verifier_present():
        assert "evidence_unbound" in direct["reasons"]
    else:
        assert "signature_unverifiable" in direct["reasons"]


def test_unverified_git_logs_and_paths_stay_intermediate(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "tools.wd_stage_receipt.ephemeral_signature",
        lambda _body: (_ for _ in ()).throw(AssertionError("validator must not sign")),
    )
    missing = _offline_stage(tmp_path, "missing-log")[0]
    receipt_path = Path(missing["receipt_path"])
    original = receipt_path.read_text(encoding="utf-8")
    unsigned = json.loads(original)
    unsigned.pop("ephemeral_signature", None)
    receipt_path.write_text(json.dumps(unsigned), encoding="utf-8")
    unsigned_result = validate_offline_evidence(missing)
    assert unsigned_result["accepted"] is False
    assert unsigned_result["record_kind"] == "intermediate"
    assert unsigned_result["signed"] is False
    assert unsigned_result["reasons"] == ["signature_unverifiable"]
    receipt_path.write_text(original, encoding="utf-8")
    (Path(missing["scratch_root"]) / "python-3.11.log").unlink()
    missing_result = validate_offline_evidence(missing)
    assert missing_result["accepted"] is False
    assert missing_result["record_kind"] == "intermediate"
    assert missing_result["signed"] is False
    assert "versions_missing" in missing_result["reasons"]

    failed = _offline_stage(tmp_path, "failed-log")[0]
    (Path(failed["scratch_root"]) / "python-3.12.log").write_bytes(b"FAIL python-3.12\n")
    failed_result = validate_offline_evidence(failed)
    assert failed_result["signed"] is False
    assert "log_failed" in failed_result["reasons"]

    unverified = _offline_stage(tmp_path, "version")[0]
    (Path(unverified["scratch_root"]) / "powershell-7.log").write_bytes(b"PASS powershell-7\n")
    unverified_result = validate_offline_evidence(unverified)
    assert unverified_result["signed"] is False
    assert "version_unverified" in unverified_result["reasons"]

    dirty = _offline_stage(tmp_path, "dirty-git")[0]
    (Path(dirty["repo"]) / "extra.txt").write_bytes(b"dirty\n")
    dirty_result = validate_offline_evidence(dirty)
    assert dirty_result["signed"] is False
    assert "git_unverified" in dirty_result["reasons"]

    wrong = _offline_stage(tmp_path, "wrong-head")[0]
    wrong["expected_head"] = "ab" * 20
    assert "git_unverified" in validate_offline_evidence(wrong)["reasons"]

    swapped = _offline_stage(tmp_path, "swapped-commit")[0]
    receipt_path = Path(swapped["receipt_path"])
    stored = json.loads(receipt_path.read_text(encoding="utf-8"))
    stored["commit"] = stored["base"]
    stored.pop("ephemeral_signature", None)
    stored.pop("accepted", None)
    stored.pop("signed", None)
    stored["ephemeral_signature"] = _signature_for_fixture(measurement_bytes(stored))
    receipt_path.write_text(json.dumps(stored), encoding="utf-8")
    swapped_result = validate_offline_evidence(swapped)
    assert swapped_result["accepted"] is False
    assert "git_unverified" in swapped_result["reasons"]

    drive = _offline_stage(tmp_path, "drive")[0]
    drive["scratch_root"] = "C:\\"
    assert validate_offline_evidence(drive)["reasons"] == ["path_drive_root"]

    live = _offline_stage(tmp_path, "live")[0]
    live["live_deploy"] = True
    assert validate_offline_evidence(live)["reasons"] == ["live_refused"]


def test_reparse_and_existing_output_are_refused(tmp_path):
    payload, _record, body = _offline_stage(tmp_path, "exclusive")
    del body
    root = Path(payload["scratch_root"])
    occupied = root / "out.json"
    occupied.write_text("already", encoding="utf-8")
    payload["output_path"] = str(occupied)
    occupied_result = validate_offline_evidence(payload)
    assert occupied_result["accepted"] is False
    assert occupied_result["signed"] is False
    assert "output_not_exclusive" in occupied_result["reasons"]
    assert occupied.read_text(encoding="utf-8") == "already"
    for path in (root / "out.json:stream", root / "new.json.", tmp_path / "outside.json"):
        payload["output_path"] = str(path)
        refused = validate_offline_evidence(payload)
        assert refused["accepted"] is False
        assert "path_ambiguous" in refused["reasons"]

    link = tmp_path / "scratch-link"
    _reparse(link, root)
    linked = dict(payload)
    linked.pop("output_path", None)
    linked["scratch_root"] = str(link)
    linked_result = validate_offline_evidence(linked)
    assert linked_result["accepted"] is False
    assert linked_result["reasons"] == ["path_reparse"]


def test_runner_has_no_stage_command_or_injected_search_path(tmp_path):
    script = RUNNER.read_text(encoding="utf-8")
    assert "PYTHONPATH" not in script
    assert "RunStage" not in script
    assert "-StageOnly" in script
    assert "-SkipTaskRegistration" in script
    assert "-SkipGrokResolve" in script
    assert "Deploy-WdRebootBundle.ps1" in script
    source = (RUNNER.parent / "wd_stage_receipt.py").read_text(encoding="utf-8")
    assert "zero-wait-603d6bd3" not in script
    assert "zero-wait-603d6bd3" not in source
    assert "py -3" not in source
    assert "Get-Command" not in script
    assert "argument_list_unavailable" in script
    assert "StageOnly_timeout" in script
    assert "taskkill.exe" in script
    assert _PYTHON_IDENTITY_ARGS == ("-I", "-c", "import sys; print(sys.executable)")
    assert '"-E"' in script and '"-s"' in script
    payload, _record, body = _offline_stage(tmp_path, "runner")
    payload_path = Path(payload["scratch_root"]) / "payload.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    out = Path(payload["scratch_root"]) / "validator-out.json"
    marker = Path(payload["scratch_root"]) / "should-not-run.txt"
    outside = tmp_path / "outside.ps1"
    outside.write_text(f"Set-Content -LiteralPath '{marker}' -Value ran\n", encoding="utf-8")
    shell = _pwsh()
    refused = subprocess.run(
        [
            shell, "-NoProfile", "-File", str(RUNNER),
            "-ScratchRoot", payload["scratch_root"],
            "-PayloadPath", str(payload_path),
            "-Python", sys.executable,
            "-RunStage", str(outside),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0
    assert not marker.exists()
    if not _isolated_verifier(sys.executable):
        completed = subprocess.run(
            [
                shell, "-NoProfile", "-File", str(RUNNER),
                "-ScratchRoot", payload["scratch_root"],
                "-PayloadPath", str(payload_path),
                "-Python", sys.executable,
                "-OutPath", str(out),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert completed.returncode != 0
        saved = json.loads(completed.stdout)
        assert saved["accepted"] is False
        assert "signature_unverifiable" in saved["reasons"]
        assert saved["live_deploy"] is False
        return
    completed = subprocess.run(
        [
            shell, "-NoProfile", "-File", str(RUNNER),
            "-ScratchRoot", payload["scratch_root"],
            "-PayloadPath", str(payload_path),
            "-Python", sys.executable,
            "-OutPath", str(out),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["accepted"] is True
    assert saved["live_deploy"] is False
    again = subprocess.run(
        [
            shell, "-NoProfile", "-File", str(RUNNER),
            "-ScratchRoot", payload["scratch_root"],
            "-PayloadPath", str(payload_path),
            "-Python", sys.executable,
            "-OutPath", str(out),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert again.returncode != 0
    assert json.loads(out.read_text(encoding="utf-8"))["accepted"] is True


_FAKE_DEPLOY = """param(
    [switch]$StageOnly,
    [string]$MachineRoot,
    [string]$BundleStore,
    [switch]$SkipTaskRegistration,
    [switch]$SkipGrokResolve
)
$ErrorActionPreference = "Stop"
if (-not $StageOnly -or -not $SkipTaskRegistration -or -not $SkipGrokResolve) { exit 2 }
if (-not $MachineRoot -or -not $BundleStore) { exit 2 }
if ($env:WD_STAGE_TEST_SLEEP) { Start-Sleep -Seconds ([int]$env:WD_STAGE_TEST_SLEEP); exit 0 }
$repo = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\\..\\.."))
if ($MachineRoot.TrimEnd("\\") -eq $repo.TrimEnd("\\")) { exit 2 }
$topText = & git -C $repo rev-parse --show-toplevel
if ($LASTEXITCODE -ne 0) { exit 2 }
$top = [System.IO.Path]::GetFullPath(([string]$topText).Trim()).TrimEnd("\")
if ($top -ne $repo.TrimEnd("\")) { exit 2 }
$headText = & git -C $repo rev-parse HEAD
if ($LASTEXITCODE -ne 0) { exit 2 }
$head = ([string]$headText).Trim()
$dest = Join-Path $BundleStore $head
[void][System.IO.Directory]::CreateDirectory($dest)
$launcherPath = Join-Path $dest "start-wd-all.ps1"
[System.IO.File]::WriteAllBytes($launcherPath, [byte[]](0x73,0x74,0x61,0x72,0x74,0x2d,0x61,0x6c,0x6c,0x0a))
$hash = (Get-FileHash -LiteralPath $launcherPath -Algorithm SHA256).Hash.ToLowerInvariant()
$manifest = '{"source_commit":"' + $head + '","files":{"start-wd-all.ps1":"' + $hash + '"}}'
[System.IO.File]::WriteAllText((Join-Path $dest "deployment-manifest.json"), $manifest)
[System.IO.File]::WriteAllBytes((Join-Path $dest "external.bin"), [byte[]](0x65,0x78,0x74,0x65,0x72,0x6e,0x61,0x6c,0x2d,0x70,0x69,0x6e,0x0a))
exit 0
"""
_LOCAL_PIN = Path(__file__).resolve().parents[2] / ".codex-audit" / "stage-interpreter-pin.json"
_LOCAL_PIN_SHA = _LOCAL_PIN.with_suffix(".sha256")


def _manifest_bytes(pin: str, head: str) -> bytes:
    return json.dumps(
        {"files": {"start-wd-all.ps1": pin}, "source_commit": head},
        sort_keys=True,
    ).encode("utf-8")


@functools.lru_cache(maxsize=8)
def _sha_file(path: str) -> str:
    return sha256_hex(Path(path).read_bytes())


def _system32_powershell() -> Path:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    path = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not path.is_file():
        pytest.fail("System32 Windows PowerShell is absent")
    return path


def _pinned_entry(path: Path) -> dict[str, str]:
    chosen = os.path.abspath(path)
    return {"path": chosen, "sha256": _sha_file(chosen)}


def _synthetic_pin(tmp_path: Path) -> tuple[Path, str]:
    interpreters = {}
    root = tmp_path / "pin-binaries"
    root.mkdir()
    for name in ("python-3.11", "python-3.12", "python-3.13"):
        binary = root / name / "python.exe"
        binary.parent.mkdir()
        binary.write_bytes(f"not-a-runtime-{name}\n".encode("ascii"))
        interpreters[name] = _pinned_entry(binary)
    document = {
        "schema": "wd.stage-interpreter-pin.v1",
        "interpreters": interpreters,
        "shells": {
            "powershell-5.1": _pinned_entry(_system32_powershell()),
            "powershell-7": _pinned_entry(Path(_pwsh())),
        },
        "signer": _pinned_entry(_plain_signer()),
    }
    pin = tmp_path / "interpreter-pin.json"
    data = json.dumps(document, sort_keys=True).encode("utf-8")
    pin.write_bytes(data)
    return pin, sha256_hex(data)


def _audit_parent(tmp_path: Path) -> Path:
    parent = tmp_path / ".codex-audit" / "stage space"
    parent.mkdir(parents=True, exist_ok=True)
    return parent


def _outside_parent(tmp_path: Path) -> Path:
    parts = tmp_path.parts
    if ".codex-audit" in parts:
        anchor = Path(*parts[: parts.index(".codex-audit")])
        parent = anchor.parent / "wd-stage-portability-not-audit"
    else:
        parent = tmp_path / "not-audit"
    parent.mkdir(parents=True, exist_ok=True)
    return parent


def _local_pin() -> tuple[Path, str] | None:
    if not _LOCAL_PIN.is_file() or not _LOCAL_PIN_SHA.is_file():
        return None
    expected = _LOCAL_PIN_SHA.read_text(encoding="ascii").strip().lower()
    if sha256_hex(_LOCAL_PIN.read_bytes()) != expected:
        return None
    if load_interpreter_pin(str(_LOCAL_PIN), expected) is None:
        return None
    return _LOCAL_PIN, expected


def _git_repo(path: Path) -> tuple[str, str]:
    path.mkdir(parents=True)
    subprocess.run(["git", "-C", str(path), "init"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "stage@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "stage"], check=True)
    tracked = path / "tracked.txt"
    tracked.write_bytes(b"base\n")
    subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "base"], check=True, capture_output=True, text=True)
    base = _git(path, "rev-parse", "HEAD")
    deploy = path / "ops" / "windows" / "reboot" / "Deploy-WdRebootBundle.ps1"
    deploy.parent.mkdir(parents=True)
    deploy.write_text(_FAKE_DEPLOY, encoding="ascii", newline="\n")
    tracked.write_bytes(b"head\n")
    subprocess.run(["git", "-C", str(path), "add", "tracked.txt", "ops"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "head"], check=True, capture_output=True, text=True)
    return base, _git(path, "rev-parse", "HEAD")


def _pin_signer(pin: tuple[Path, str]) -> str:
    document = json.loads(Path(pin[0]).read_text(encoding="utf-8"))
    signer = document["signer"]["path"]
    if not isinstance(signer, str) or not signer:
        raise AssertionError("pin signer path is missing")
    return signer


def _measure(
    repo: Path,
    scratch: Path,
    head: str,
    base: str,
    pin: tuple[Path, str] | None,
    timeout_seconds: int | None = None,
    python: str | None = None,
    output: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    body = {
        "repo": str(repo),
        "expected_head": head,
        "expected_base": base,
        "live_deploy": False,
    }
    if pin is not None:
        body["interpreter_pin_path"] = str(pin[0])
        body["interpreter_pin_sha256"] = pin[1]
    chosen = python
    if chosen is None and pin is not None:
        chosen = _pin_signer(pin)
    if chosen is None:
        chosen = str(Path(sys.executable))
    payload_path = scratch.parent / f"payload-{scratch.name}.json"
    payload_path.write_text(json.dumps(body), encoding="utf-8")
    command = [
        _pwsh(), "-NoProfile", "-File", str(RUNNER),
        "-ScratchRoot", str(scratch),
        "-PayloadPath", str(payload_path),
        "-Python", chosen,
        "-Measure",
    ]
    if timeout_seconds is not None:
        command.extend(["-DeployTimeoutSeconds", str(timeout_seconds)])
    if output is not None:
        command.extend(["-OutPath", str(output)])
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=None if timeout_seconds is None else timeout_seconds + 20,
    )


def test_unbound_runner_starts_no_process(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("process started")

    monkeypatch.setattr("tools.wd_stage_receipt.subprocess.run", boom)
    assert _run_provenance("python-3.13", ("py", "-3.13", "-V")) is None


def test_wrong_pin_hash_starts_no_process(tmp_path, monkeypatch):
    payload = _measured_payload(tmp_path)
    payload.pop("provenance_runner")
    pin, _digest = _synthetic_pin(tmp_path)
    payload["interpreter_pin_path"] = str(pin)
    payload["interpreter_pin_sha256"] = "0" * 64

    def boom(*_args, **_kwargs):
        raise AssertionError("process started")

    monkeypatch.setattr("tools.wd_stage_receipt.subprocess.run", boom)
    result = execute_disposable_stage(payload)
    assert result["accepted"] is False
    assert result["reasons"] == ["version_unverified"]


def test_bound_runner_rejects_substituted_args_before_launch(tmp_path, monkeypatch):
    pin, digest = _synthetic_pin(tmp_path)
    pins = load_interpreter_pin(str(pin), digest)
    assert pins is not None
    calls = []

    def record(argv, **_kwargs):
        calls.append(list(argv))
        raise AssertionError("process started")

    monkeypatch.setattr("tools.wd_stage_receipt.subprocess.run", record)
    runner = bind_provenance(pins)
    command = provenance_commands(pins)[0][1]
    assert runner("python-3.11", ("py", "-3.11", "-V")) is None
    assert runner("python-3.11", command + ("-c", "import sys")) is None
    assert calls == []


def test_local_pin_matches_version_and_binary():
    located = _local_pin()
    if located is None:
        pytest.skip("local interpreter pin is absent")
    pin, digest = located
    pins = load_interpreter_pin(str(pin), digest)
    assert pins is not None
    runner = bind_provenance(pins)
    seen = {}
    for name, command in provenance_commands(pins):
        if not name.startswith("python-"):
            continue
        assert command[1:] == ("-V",)
        text = runner(name, command)
        assert text is not None
        seen[name] = text.strip()
        assert runner(name, ("py", "-3.13", "-V")) is None
        assert runner(name, command + ("-c", "import sys")) is None
    assert set(seen) == {"python-3.11", "python-3.12", "python-3.13"}
    for name, text in seen.items():
        assert text.startswith("Python " + name.removeprefix("python-"))


def test_measure_refuses_dirty_existing_and_missing_without_writing(tmp_path):
    parent = _audit_parent(tmp_path)
    pin = _synthetic_pin(tmp_path)
    repo = tmp_path / "repo space"
    base, head = _git_repo(repo)
    missing = parent / f"missing {uuid.uuid4().hex}"
    bare = tmp_path / "bare-repo"
    _git_repo(bare)
    deploy = bare / "ops" / "windows" / "reboot" / "Deploy-WdRebootBundle.ps1"
    deploy.unlink()
    subprocess.run(["git", "-C", str(bare), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(bare), "commit", "-m", "remove deploy"], check=True, capture_output=True, text=True)
    bare_head = _git(bare, "rev-parse", "HEAD")
    refused = _measure(bare, missing, bare_head, _git(bare, "rev-parse", "HEAD^"), pin)
    assert refused.returncode != 0
    assert "scope_missing" in refused.stderr
    assert not missing.exists()

    unpinned = parent / f"unpinned {uuid.uuid4().hex}"
    no_pin = _measure(repo, unpinned, head, base, None)
    assert no_pin.returncode != 0
    assert "version_unverified" in no_pin.stderr
    assert not unpinned.exists()

    dirty_scratch = parent / f"dirty {uuid.uuid4().hex}"
    (repo / "tracked.txt").write_bytes(b"dirty\n")
    dirty = _measure(repo, dirty_scratch, head, base, pin)
    assert dirty.returncode != 0
    assert "git_unverified" in dirty.stderr
    assert not dirty_scratch.exists()
    (repo / "tracked.txt").write_bytes(b"head\n")

    occupied = parent / f"occupied {uuid.uuid4().hex}"
    occupied.mkdir()
    marker = occupied / "keep.txt"
    marker.write_text("keep", encoding="ascii")
    try:
        existing = _measure(repo, occupied, head, base, pin)
        assert existing.returncode != 0
        assert "scratch_refused" in existing.stderr
        assert marker.read_text(encoding="ascii") == "keep"
        assert not (occupied / "stage-machine").exists()
    finally:
        shutil.rmtree(occupied, ignore_errors=True)

    outside_parent = _outside_parent(tmp_path)
    outside = outside_parent / f"new {uuid.uuid4().hex}"
    off_audit = _measure(repo, outside, head, base, pin)
    assert off_audit.returncode != 0
    assert "scratch_refused" in off_audit.stderr
    assert not outside.exists()

    nested_parent = repo / ".codex-audit"
    nested_parent.mkdir()
    nested = nested_parent / "new"
    live = _measure(repo, nested, head, base, pin)
    assert live.returncode != 0
    assert "scratch_refused" in live.stderr
    assert not nested.exists()


def test_measure_isolated_new_scratch_with_spaces(tmp_path):
    located = _local_pin()
    if located is None:
        pytest.skip("local interpreter pin is absent")
    parent = _audit_parent(tmp_path)
    scratch = parent / f"new {uuid.uuid4().hex}"
    repo = tmp_path / "repo space"
    base, head = _git_repo(repo)
    assert not scratch.exists()
    try:
        signer = _pin_signer(located)
        destination = scratch / "final result.json"
        completed = _measure(repo, scratch, head, base, located, output=destination)
        saved = json.loads(completed.stdout)
        assert saved["live_deploy"] is False
        assert saved["activation"] is False
        assert saved["studies"] == "HOLD"
        assert _git(repo, "status", "--porcelain") == ""
        assert (scratch / "external.bin").read_bytes() == b"external-pin\n"
        assert not (repo / "touched-live.txt").exists()
        if _isolated_verifier(signer):
            assert completed.returncode == 0, completed.stderr
            assert saved["accepted"] is True
            assert json.loads(destination.read_text(encoding="utf-8")) == saved
        else:
            assert not destination.exists()
            assert completed.returncode != 0
            assert saved["accepted"] is False
            assert "signature_unverifiable" in saved["reasons"]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def test_measure_refuses_explicit_signer_mismatch(tmp_path):
    located = _local_pin()
    if located is None:
        pytest.skip("local interpreter pin is absent")
    document = json.loads(located[0].read_text(encoding="utf-8"))
    signer = os.path.normcase(document["signer"]["path"])
    other = None
    for entry in document["interpreters"].values():
        path = entry["path"]
        if isinstance(path, str) and os.path.normcase(path) != signer:
            other = path
            break
    if other is None:
        pytest.fail("the pin has no interpreter path distinct from the signer")
    parent = _audit_parent(tmp_path)
    scratch = parent / f"mismatch {uuid.uuid4().hex}"
    repo = tmp_path / "repo space"
    base, head = _git_repo(repo)
    completed = _measure(repo, scratch, head, base, located, python=other)
    assert completed.returncode != 0
    assert "signer_unpinned" in completed.stderr
    assert not scratch.exists()


def test_short_write_completes_and_second_create_is_refused(tmp_path, monkeypatch):
    target = tmp_path / "exclusive.txt"
    real_write = os.write

    def one_byte(handle, data):
        return real_write(handle, bytes(data[:1]))

    monkeypatch.setattr(os, "write", one_byte)
    assert write_exclusive(target, "abcd") is None
    assert target.read_bytes() == b"abcd"
    assert write_exclusive(target, "zzzz") == "output_not_exclusive"
    assert target.read_bytes() == b"abcd"


def test_stale_manifest_source_commit_is_refused(tmp_path):
    payload, _record, _body = _offline_stage(tmp_path, "stale-source")
    root = Path(payload["scratch_root"])
    manifest = json.loads((root / "deployment-manifest.json").read_text(encoding="utf-8"))
    manifest["source_commit"] = "0" * 40
    (root / "deployment-manifest.json").write_bytes(
        json.dumps(manifest, sort_keys=True).encode("utf-8")
    )
    result = validate_offline_evidence(payload)
    assert result["accepted"] is False
    assert "manifest_source" in result["reasons"]


def test_ambient_signer_starts_no_process(tmp_path, monkeypatch):
    payload = _measured_payload(tmp_path)
    payload.pop("provenance_runner")
    monkeypatch.setattr(
        "tools.wd_stage_receipt.load_interpreter_pin",
        lambda *_args: {"signer": (sys.executable, "ab" * 32)},
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("process started")

    monkeypatch.setattr("tools.wd_stage_receipt.subprocess.run", boom)
    result = execute_disposable_stage(payload)
    assert result["accepted"] is False
    assert result["reasons"] == ["signer_ambient"]


def test_measure_refuses_short_name_and_reparse_parent(tmp_path):
    parent = _audit_parent(tmp_path)
    pin = _synthetic_pin(tmp_path)
    repo = tmp_path / "repo space"
    base, head = _git_repo(repo)
    short = parent / f"WD-REB~1 {uuid.uuid4().hex}"
    refused = _measure(repo, short, head, base, pin)
    assert refused.returncode != 0
    assert "scratch_refused" in refused.stderr
    assert not short.exists()

    real = parent / "real-parent"
    real.mkdir()
    link = parent / "link-parent"
    _reparse(link, real)
    linked = link / f"new {uuid.uuid4().hex}"
    reparse = _measure(repo, linked, head, base, pin)
    assert reparse.returncode != 0
    assert "scratch_refused" in reparse.stderr
    assert not linked.exists()
    assert [path.name for path in real.iterdir()] == [f"payload-{linked.name}.json"]


def test_measure_timeout_kills_the_child(tmp_path, monkeypatch):
    monkeypatch.setenv("WD_STAGE_TEST_SLEEP", "30")
    parent = _audit_parent(tmp_path)
    pin = _synthetic_pin(tmp_path)
    repo = tmp_path / "repo space"
    base, head = _git_repo(repo)
    scratch = parent / f"timeout {uuid.uuid4().hex}"
    try:
        completed = _measure(repo, scratch, head, base, pin, timeout_seconds=2)
        assert completed.returncode != 0
        assert "StageOnly_timeout" in completed.stderr
        assert _git(repo, "status", "--porcelain") == ""
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
