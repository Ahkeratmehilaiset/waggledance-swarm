"""Exercise the optional display with inert files and no real fleet launches."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

OPS = Path(__file__).resolve().parents[2] / "ops/windows/reboot"
NAME = "start-wd-quota-cockpit.ps1"


def test_auto_only():
    deploy = (OPS / "Deploy-WdRebootBundle.ps1").read_text(encoding="utf-8-sig")
    start = deploy.index("Write-Host ([string](Open-WdMindOwner")
    block = deploy[start:deploy.index("    return\n}", start)]
    assert deploy.count(NAME) == 2  # launcher and manifest
    assert "Read-WdWrapperPinnedText $quotaPath" in block
    assert "RunId = $targetParameters['RunId']" in block
    assert block.index("-CheckOnly") < block.index("& $port.StartTab")
    assert "Write-Warning" in block


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
@pytest.mark.parametrize("case", ["check", "watch", "duplicate", "unreadable", "denied", "changed", "badpin", "missing", "dotted", "dotdot", "hidden", "dot"])
def test_cockpit(tmp_path, case):
    script = tmp_path / NAME
    app = tmp_path / "fake cockpit.py"
    app.write_text("import sys\nprint('|'.join(sys.argv[1:]))\n", encoding="ascii")
    source = (OPS / NAME).read_text(encoding="utf-8-sig")
    # Keep tests independent of the interactive user's elevation and live mutex.
    source = source.replace("if ([Security.Principal.WindowsPrincipal]", "if ($false -and [Security.Principal.WindowsPrincipal]")
    source = source.replace("WdQuotaCockpit-", "Test-" + tmp_path.name)
    source = source.replace(r"Join-Path $HOME 'Downloads\wd-quota-cockpit\wd_quota_cockpit.py'",
                            "Join-Path $PSScriptRoot 'fake cockpit.py'")
    source = source.replace("091527A709412D4C40D30E1658A53D12B0449203D471A26931EFEFA5C4E60A65", digest(app))
    assert "Downloads" not in source
    script.write_text(source, encoding="utf-8-sig")
    fleet = tmp_path / "wd-fleet.json"
    fleet.write_text(json.dumps({"handshake_root": str(tmp_path)}))
    run_id = {"dotted": "restore.2026-12-14", "dotdot": "..", "hidden": ".x", "dot": "."}.get(case, "new-run")
    if case in ("check", "watch", "duplicate", "unreadable", "denied", "changed", "badpin", "dotted"):
        (tmp_path / run_id).mkdir()
    exe = Path(sys.executable)
    manifest = tmp_path / "deployment-manifest.json"
    manifest.write_text(json.dumps({
        "files": {NAME: digest(script), fleet.name: digest(fleet)},
        "bridge_code_package": {"python_executable": str(exe), "python_executable_sha256": digest(exe)}
    }))
    pin = digest(manifest) if case != "badpin" else "0" * 64
    if case == "changed":
        app.write_text("raise SystemExit(4)")
    mock = "function Get-CimInstance { }"
    if case == "duplicate":
        mock = "function Get-CimInstance { [pscustomobject]@{CommandLine = $cockpit + ' --watch 30'} }"
    if case == "unreadable":
        mock = "function Get-CimInstance { [pscustomobject]@{CommandLine = $null} }"
    if case == "denied":
        mock = "function Get-CimInstance { throw 'CIM denied' }"
    command = f"{mock}; & ./{NAME} -ExpectedManifestHash {pin} -RunId {run_id}"
    if case in ("check", "dotted", "dot", "dotdot", "hidden"):
        command += " -CheckOnly"
    run = subprocess.run([shutil.which("powershell.exe"), "-NoProfile", "-Command", command],
                         cwd=tmp_path, capture_output=True, text=True, timeout=30)
    if case in ("dot", "dotdot", "hidden"):
        assert run.returncode != 0 and "ParameterArgumentValidationError" in run.stderr
        return
    if case in ("unreadable", "denied"):
        assert run.returncode != 0
        assert ("unreadable" if case == "unreadable" else "CIM denied") in run.stderr
        assert "--export-report" not in run.stdout
        return
    if case in ("changed", "badpin", "missing"):
        assert run.returncode != 0
        assert ("Missing fleet" if case == "missing" else "hash mismatch") in run.stderr
    else:
        assert run.returncode == 0, run.stderr
        if case == "watch":
            assert "--watch|30|--horizon-mins|60|--no-auto-phase|--export-report|--handshakes|" + str(tmp_path / "new-run") in run.stdout
        else:
            assert ("True" if case in ("check", "dotted") else "already running") in run.stdout
            assert "--export-report" not in run.stdout
