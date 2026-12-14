# SPDX-License-Identifier: BUSL-1.1
"""Exercise a provider update in the normal scheduled runner, with no provider calls."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOSTS = [h for h in ("powershell", "pwsh") if sys.platform == "win32" and shutil.which(h)]
PYTHON = sys.executable
if "WindowsApps" in PYTHON:
    local = Path(os.environ["LOCALAPPDATA"]) / "Programs/Python/Python313/python.exe"
    if local.is_file():
        PYTHON = str(local)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("host", HOSTS or [None])
def test_update_and_recovery_one_provider_at_a_time(tmp_path, host):
    if not host:
        pytest.skip("Windows PowerShell required")
    tool = tmp_path / "tools"
    tool.mkdir()
    collector = tool / "bridge_capacity_collector.py"
    collector.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    sources = {"tools\\bridge_capacity_collector.py": digest(collector)}
    for leaf in ("bridge_capacity_advisor.py", "wd_agy_capacity.py", "wd_grok_capacity.py"):
        file = tool / leaf
        file.write_text("# fixture\n")
        sources["tools\\" + leaf] = digest(file)
    manifest = dict(schema="wd.capacity-observer-install.v1", execution_mode="metadata_only",
                    python=PYTHON, python_sha256=digest(Path(PYTHON)), files=sources,
                    store=str(tmp_path / "data.sqlite"), provider_fallbacks={})
    for kind in ("codex", "grok", "agy"):
        original = tmp_path / (kind + ".exe")
        original.write_bytes(kind.encode())
        fallback = tmp_path / "provider-tools" / original.name
        fallback.parent.mkdir(exist_ok=True)
        fallback.write_bytes(original.read_bytes())
        manifest[kind] = str(original)
        manifest[kind + "_sha256"] = digest(original)
        manifest["provider_fallbacks"][kind] = "provider-tools\\" + original.name

    record = tmp_path / "manifest.json"
    record.write_text(json.dumps(manifest))
    command = [host, "-NoProfile", "-NonInteractive", "-File",
               str(ROOT / "ops/windows/reboot/Invoke-WdCapacityObserver.ps1"),
               "-ManifestPath", str(record), "-ManifestSha256", digest(record)]

    def paths():
        proc = subprocess.run(command, capture_output=True, text=True, timeout=40)
        assert proc.returncode == 0, proc.stderr
        result = {}
        for line in proc.stdout.splitlines():
            args = json.loads(line)
            provider = args[args.index("--worker-usage")+1] if "--worker-usage" in args else "codex"
            flag = "--codex-executable" if provider == "codex" else "--worker-executable"
            result[provider] = Path(args[args.index(flag)+1]) if flag in args else None
        return result

    normal = {p: Path(manifest[k]) for p, k in (("gemini", "agy"), ("grok", "grok"), ("codex", "codex"))}
    expected = {p: tmp_path / "provider-tools" / exe.name for p, exe in normal.items()}
    assert paths() == expected
    for provider, original in normal.items():
        original.write_bytes(b"updated vendor bytes")
        assert paths() == expected
    expected["gemini"].write_bytes(b"damaged fallback")
    expected["gemini"] = None
    assert paths() == expected
    normal["gemini"].write_bytes(b"agy")
    assert paths() == dict(expected, gemini=normal["gemini"])
