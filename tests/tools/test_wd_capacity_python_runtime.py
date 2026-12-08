# SPDX-License-Identifier: BUSL-1.1
"""Exercise the private interpreter after an upstream Python installation disappears."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "ops/windows/reboot/WdCapacityPythonRuntime.ps1"
HOSTS = [host for host in ("powershell", "pwsh") if os.name == "nt" and shutil.which(host)]
TOOLS = (
    "bridge_capacity_advisor", "bridge_capacity_attribution", "bridge_capacity_collector",
    "bridge_capacity_recovery", "bridge_model_qualification", "wd_agy_capacity",
    "wd_capacity_lane_view", "wd_capacity_pool_map", "wd_grok_billing_log", "wd_grok_capacity",
)


def windows_python():
    explicit = os.environ.get("WD_CAPACITY_TEST_PYTHON")
    if explicit:
        candidate = Path(explicit).resolve()
        if candidate.name.lower() != "python.exe" or not (candidate.parent / "Lib/sqlite3/dbapi2.py").is_file():
            pytest.fail("WD_CAPACITY_TEST_PYTHON must name python.exe in a standard Windows CPython layout")
        return candidate

    candidates = [Path(sys.base_prefix) / "python.exe"]
    if "LOCALAPPDATA" in os.environ:
        candidates.extend(sorted((Path(os.environ["LOCALAPPDATA"]) / "Programs/Python").glob("Python3*/python.exe")))
    for candidate in candidates:
        if (candidate.parent / "Lib/sqlite3/dbapi2.py").is_file() and "WindowsApps" not in candidate.parts:
            return candidate
    pytest.skip("standard Windows CPython installation unavailable")


def powershell(host, script, **env):
    return subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop'; Set-StrictMode -Version Latest; . $env:WD_RUNTIME_HELPER; " + script],
        capture_output=True, text=True, timeout=90,
        env=dict(os.environ, WD_RUNTIME_HELPER=str(HELPER), **{k: str(v) for k, v in env.items()}),
    )


@pytest.fixture(scope="module", params=HOSTS or [None])
def runtime(tmp_path_factory, request):
    host = request.param
    if not host:
        pytest.skip("Windows PowerShell unavailable")
    root = tmp_path_factory.mktemp("private-runtime")
    release = root / "release"
    tools = release / "tools"
    tools.mkdir(parents=True)
    pins = {}
    for name in TOOLS:
        dest = tools / (name + ".py")
        shutil.copyfile(ROOT / "tools" / dest.name, dest)
        pins["tools\\" + dest.name] = hashlib.sha256(dest.read_bytes()).hexdigest()
    (root / "tools.json").write_text(json.dumps(pins), encoding="ascii")
    # Build a disposable replica of the selected stdlib/native inputs. A real
    # upstream upgrade may remove or replace every one of them after install.
    proc = powershell(host, """
        $plan = Get-WdCapacityPythonRuntimePlan $env:WD_PYTHON
        $source = Split-Path $env:WD_PYTHON -Parent
        foreach ($file in $plan.Sources.Values) {
            $target = Join-Path $env:WD_UPSTREAM ($file.Substring($source.Length+1))
            [void][IO.Directory]::CreateDirectory((Split-Path $target -Parent))
            [IO.File]::Copy($file, $target)
        }
        $zip = $plan.Generated.Keys | Where-Object { $_ -like '*.zip' }
        $archive = Join-Path $env:WD_ROOT 'stdlib.zip'
        [IO.File]::WriteAllBytes($archive,$plan.Generated[$zip])
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($archive,(Join-Path $env:WD_UPSTREAM 'Lib'))
        $injected=Join-Path $env:WD_UPSTREAM 'Lib/encodings/unexpected.py'
        [IO.File]::WriteAllText($injected,'raise AssertionError()')
        $private = Get-WdCapacityPythonRuntimePlan (Join-Path $env:WD_UPSTREAM 'python.exe')
        if ($plan.Digest -cne $private.Digest) { throw 'pin set must be reproducible and exclude unrelated files' }
        Install-WdCapacityPythonRuntime -Plan $private -Release $env:WD_RELEASE
        $tools = Get-Content -Raw (Join-Path $env:WD_ROOT 'tools.json') | ConvertFrom-Json
        Assert-WdCapacityPythonRuntime -Release $env:WD_RELEASE -Files $private.Files -ObserverFiles $tools
        $private.Files | ConvertTo-Json
    """, WD_PYTHON=windows_python(), WD_UPSTREAM=root / "upstream", WD_ROOT=root, WD_RELEASE=release)
    assert proc.returncode == 0, proc.stderr
    pins = json.loads(proc.stdout)
    (root / "runtime.json").write_text(json.dumps(pins), encoding="ascii")
    (root / "upstream").rename(root / "retired-upstream")
    (root / "upstream").mkdir()
    (root / "upstream/python.exe").write_bytes(b"replaced upstream executable")
    return host, root, release


def test_observer_works_after_upstream_replacement(runtime):
    _, root, release = runtime
    python = release / "python/python.exe"
    observer = release / "tools/bridge_capacity_collector.py"
    # Current directory and inherited package/startup settings must not be import roots.
    cwd = root / "working-dir"
    cwd.mkdir()
    (cwd / "json.py").write_text("raise RuntimeError('untrusted cwd')", encoding="ascii")
    (cwd / "sitecustomize.py").write_text("raise RuntimeError('untrusted startup')", encoding="ascii")
    env = dict(os.environ, PYTHONPATH=str(cwd), PYTHONHOME=str(root / "upstream"),
               PYTHONUSERBASE=str(cwd), PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
    cmd = [str(python), "-E", "-s", "-S", "-B"]
    source_version = subprocess.check_output([str(windows_python()), "-I", "-S", "-B", "--version"], text=True, timeout=30)
    private_version = subprocess.check_output(cmd + ["--version"], cwd=cwd, env=env, text=True, timeout=30)
    assert private_version == source_version
    code = (
        "import sys, asyncio, sqlite3, json;"
        f"import {', '.join(TOOLS)};"
        "from importlib.util import find_spec;"
        "assert not find_spec('encodings.unexpected') and not find_spec('pip');"
        "assert sqlite3.connect(':memory:').execute('select 17').fetchone()==(17,);"
        "assert asyncio.run(asyncio.sleep(0, result=23))==23;\n"
        "async def native_child():\n"
        "    proc=await asyncio.create_subprocess_exec(sys.executable,'-E','-s','-S','-B','-c','pass')\n"
        "    return await proc.wait()\n"
        "assert asyncio.run(native_child())==0\n"
        "print(json.dumps(sys.path))"
    )
    proc = subprocess.run(cmd + ["-c", code], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    archive = next((release / "python").glob("python*.zip"))
    assert list(map(Path, json.loads(proc.stdout))) == [archive, python.parent, release / "tools"]
    with zipfile.ZipFile(archive) as lib:
        assert all(name.endswith(".py") and "site-packages" not in name for name in lib.namelist())
    store = str(root / "observations.sqlite")
    proc = subprocess.run(cmd + [str(observer), "--provider", "claude", "--store", store],
                          input='{"session_id":"fixture-session","model":{"id":"fixture"}}', cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    proc = subprocess.run(cmd + [str(observer), "--status", "--attribution", "--store", store],
                          cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    report = json.loads(proc.stdout)
    assert report["observations"][0]["provider"] == "claude"
    assert report["attribution"]["dispatch_enabled"] is False


@pytest.mark.parametrize("target", ["python/rogue.pth", "tools/surprise.py", "python/sqlite3.dll", "tools/__pycache__"])
def test_tamper_fails_before_interpreter_execution(runtime, target):
    host, root, release = runtime
    path = release / target
    original = path.read_bytes() if path.is_file() else None
    try:
        if target.endswith("__pycache__"):
            path.mkdir()
        else:
            path.write_bytes(b"altered")
        proc = powershell(host, """
            $files=Get-Content -Raw (Join-Path $env:WD_ROOT 'runtime.json') | ConvertFrom-Json
            $tools=Get-Content -Raw (Join-Path $env:WD_ROOT 'tools.json') | ConvertFrom-Json
            Assert-WdCapacityPythonRuntime $env:WD_RELEASE $files $tools
        """, WD_ROOT=root, WD_RELEASE=release)
        assert proc.returncode != 0
        assert "Python" in proc.stderr
    finally:
        if path.is_dir():
            path.rmdir()
        elif original is None:
            path.unlink()
        else:
            path.write_bytes(original)


def test_source_changed_during_install_leaves_no_runtime(runtime):
    host, root, _ = runtime
    pending = root / "interrupted-release"
    pending.mkdir()
    proc = powershell(host, """
        $plan = Get-WdCapacityPythonRuntimePlan $env:WD_PYTHON
        $source = $plan.Sources['sqlite3.dll']
        $previous = [IO.File]::ReadAllBytes($source)
        try {
            [IO.File]::WriteAllBytes($source, [byte[]]@(1,2))
            Install-WdCapacityPythonRuntime $plan $env:WD_RELEASE
        } finally { [IO.File]::WriteAllBytes($source, $previous) }
    """, WD_PYTHON=root / "retired-upstream/python.exe", WD_RELEASE=pending)
    assert proc.returncode != 0
    assert "integrity mismatch" in proc.stderr
    assert not list(pending.iterdir())
