# SPDX-License-Identifier: BUSL-1.1
"""Join the isolated approval-descriptor function to the runtime anchor.

The descriptor bytes come from ``New-WdMindPolicyApprovalDescriptor`` loaded
the same way as the provisioning fixture: parse the deployer and define only
that function and the readers it calls. The deployer itself is not executed.
A synthetic manifest then pins those bytes for
``create_operator_pinned_policy_anchor``.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_mind_full_runtime as runtime


_DEPLOY = _REPO_ROOT / "ops/windows/reboot/Deploy-WdRebootBundle.ps1"
_READER = _REPO_ROOT / ".agent-bridge/bin/BridgeLogReader.ps1"
_POWERSHELL = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
_POLICY = b'{"schema":"wd.mind-identifier-policy.v1","identifiers":["acct-7741"]}'
_REFERENCE = "b" * 64
_OTHER_REFERENCE = "d" * 64
_DESCRIPTOR_NAME = "wd-mind-identifier-policy-approval.json"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows descriptor provisioning")


def _quote(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _provision(tmp_path: Path, reference: str) -> tuple[bytes, str, str]:
    policy_path = tmp_path / f"policy-{reference[:8]}.json"
    policy_path.write_bytes(_POLICY)
    out_path = tmp_path / f"descriptor-{reference[:8]}.json"
    script = tmp_path / f"probe-{reference[:8]}.ps1"
    script.write_text(
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version Latest\n"
        f". {_quote(_READER)}\n"
        "$tokens=$null;$errors=$null\n"
        f"$ast=[Management.Automation.Language.Parser]::ParseFile({_quote(_DEPLOY)},[ref]$tokens,[ref]$errors)\n"
        "if($errors.Count){throw 'PARSE_FAILED'}\n"
        "$names=@('Resolve-FullPath','Assert-WdPathWithoutReparse','Read-WdMindRuntimeFileSnapshot',"
        "'New-WdMindPolicyApprovalDescriptor')\n"
        "foreach($name in $names){$f=@($ast.FindAll({param($n)$n -is "
        "[Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq $name},$true));"
        "if($f.Count -ne 1){throw 'HELPER_MISSING'};. ([scriptblock]::Create($f[0].Extent.Text))}\n"
        "try {\n"
        f" $approval=New-WdMindPolicyApprovalDescriptor -PolicyPath {_quote(policy_path)} "
        f"-ApprovalReferenceSha256 {_quote(reference)}\n"
        f" [IO.File]::WriteAllBytes({_quote(out_path)}, $approval.DescriptorBytes)\n"
        " [ordered]@{accepted=$true;policy_sha256=$approval.PolicyHash;"
        "descriptor_sha256=$approval.DescriptorHash}|ConvertTo-Json -Compress\n"
        "} catch { [ordered]@{accepted=$false;reason=$_.Exception.Message}|ConvertTo-Json -Compress;exit 23 }\n",
        encoding="utf-8",
    )
    run = subprocess.run(
        [str(_POWERSHELL), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert "acct-7741" not in run.stdout + run.stderr
    assert run.returncode == 0, run.stdout + run.stderr
    reported = json.loads(run.stdout.strip().splitlines()[-1])
    descriptor = out_path.read_bytes()
    assert reported["accepted"] is True
    assert reported["policy_sha256"] == hashlib.sha256(_POLICY).hexdigest()
    assert reported["descriptor_sha256"] == hashlib.sha256(descriptor).hexdigest()
    assert json.loads(descriptor) == {
        "schema": "wd.mind-identifier-policy-approval.v1",
        "identifier_policy_sha256": reported["policy_sha256"],
        "approval_reference_sha256": reference,
    }
    assert b"acct-7741" not in descriptor
    return descriptor, reported["policy_sha256"], reported["descriptor_sha256"]


def _manifest(descriptor_sha256: str) -> bytes:
    return json.dumps(
        {"schema_version": 1, "files": {_DESCRIPTOR_NAME: descriptor_sha256}},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _bundle(tmp_path: Path, descriptor: bytes, descriptor_sha256: str) -> tuple[Path, str]:
    root = tmp_path / "bundle"
    root.mkdir(parents=True)
    (root / _DESCRIPTOR_NAME).write_bytes(descriptor)
    manifest = _manifest(descriptor_sha256)
    (root / "deployment-manifest.json").write_bytes(manifest)
    return root, hashlib.sha256(manifest).hexdigest()


def test_provisioned_descriptor_matches_the_runtime_anchor_and_changed_pins_refuse(tmp_path: Path) -> None:
    descriptor, policy_sha, descriptor_sha = _provision(tmp_path, _REFERENCE)
    other_descriptor, _, other_sha = _provision(tmp_path, _OTHER_REFERENCE)
    assert descriptor_sha != other_sha
    bundle, manifest_sha = _bundle(tmp_path, descriptor, descriptor_sha)
    pins = dict(
        bundle_root=str(bundle),
        expected_manifest_sha256=manifest_sha,
        operator_policy_sha256=policy_sha,
        operator_approval_reference_sha256=_REFERENCE,
    )
    with pytest.raises(runtime.FullRuntimeRefused):
        runtime.create_operator_pinned_policy_anchor(**pins)
    anchor = runtime.create_operator_pinned_policy_anchor(enabled=True, **pins)
    assert type(anchor) is runtime._TrustedManifestPolicyAnchor
    assert anchor.status() == {
        "policy_binding": "MATCH",
        "approval_reference_binding": "MATCH",
        "authorization_source": "operator_supplied_pins",
        "operator_authentication": "UNKNOWN",
        "observation": "observed_at_creation",
        "reaudit_required": True,
    }
    for changes in (
        {"operator_policy_sha256": "c" * 64},
        {"operator_approval_reference_sha256": "c" * 64},
        {"expected_manifest_sha256": "c" * 64},
        {"operator_approval_reference_sha256": _OTHER_REFERENCE},
    ):
        with pytest.raises(runtime.FullRuntimeRefused):
            runtime.create_operator_pinned_policy_anchor(enabled=True, **(pins | changes))
    other_root, other_manifest = _bundle(tmp_path / "other", other_descriptor, other_sha)
    with pytest.raises(runtime.FullRuntimeRefused):
        runtime.create_operator_pinned_policy_anchor(
            enabled=True,
            bundle_root=str(other_root),
            expected_manifest_sha256=other_manifest,
            operator_policy_sha256=policy_sha,
            operator_approval_reference_sha256=_REFERENCE,
        )
    accepted = runtime.create_operator_pinned_policy_anchor(
        enabled=True,
        bundle_root=str(other_root),
        expected_manifest_sha256=other_manifest,
        operator_policy_sha256=policy_sha,
        operator_approval_reference_sha256=_OTHER_REFERENCE,
    )
    assert accepted.status()["policy_binding"] == "MATCH"
    assert accepted.status()["approval_reference_binding"] == "MATCH"
