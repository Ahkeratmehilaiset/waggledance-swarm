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


def test_contained_gemini_read_runs_in_private_runtime(runtime):
    """The Gemini job containment defines ctypes Structures; 3.14 lays them out in ctypes._layout."""
    _, root, release = runtime
    python = release / "python/python.exe"
    cwd = root / "gemini-dir"
    cwd.mkdir()
    # The private interpreter is the inert agy: the contained child runs ./usage, which
    # prints the recorded usage fixture. One poll goes through the real collector entry.
    fixture = (ROOT / "tests/tools/fixtures/wd_agy_capacity/usage_live_20261207.json").read_text(encoding="utf-8")
    (cwd / "usage").write_text(
        f"import sys\nassert sys.argv[1:] == ['--json']\nsys.stdout.write({fixture!r})\n", encoding="utf-8")
    store = root / "gemini-observations.sqlite"
    code = (
        "import pathlib, sqlite3, sys, bridge_capacity_collector as collector;"
        f"print(collector.poll_worker_usage(pathlib.Path({str(store)!r}), 'gemini', sys.executable));"
        f"print(sqlite3.connect({str(store)!r}).execute('select reason, data is not null from worker_usage').fetchall())"
    )
    env = dict(os.environ, PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
    proc = subprocess.run([str(python), "-E", "-s", "-S", "-B", "-c", code], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["observed", "[(None, 1)]"]


@pytest.mark.parametrize("host", HOSTS or [None])
def test_bootstrap_refuses_structure_layout_missing_from_archive(tmp_path, host):
    """A 3.14 archive without ctypes/_layout.py fails the self-check instead of installing."""
    if not host:
        pytest.skip("Windows PowerShell unavailable")
    source = windows_python()
    minor = int(subprocess.check_output(
        [str(source), "-I", "-S", "-B", "-c", "import sys; print(sys.version_info[1])"], text=True, timeout=30))
    release = tmp_path / "release"
    release.mkdir()
    proc = powershell(host, """
        $plan = Get-WdCapacityPythonRuntimePlan $env:WD_PYTHON
        $zipName = @($plan.Generated.Keys | Where-Object { $_ -like '*.zip' })[0]
        Add-Type -AssemblyName System.IO.Compression
        $original = New-Object IO.MemoryStream(,[byte[]]$plan.Generated[$zipName])
        $source = New-Object IO.Compression.ZipArchive($original, [IO.Compression.ZipArchiveMode]::Read)
        $buffer = New-Object IO.MemoryStream
        $copy = New-Object IO.Compression.ZipArchive($buffer, [IO.Compression.ZipArchiveMode]::Create, $true)
        $dropped = 0
        foreach ($entry in $source.Entries) {
            if ($entry.FullName -ceq 'ctypes/_layout.py') { $dropped++; continue }
            $target = $copy.CreateEntry($entry.FullName, [IO.Compression.CompressionLevel]::NoCompression)
            $in = $entry.Open(); $out = $target.Open()
            try { $in.CopyTo($out) } finally { $out.Dispose(); $in.Dispose() }
        }
        $copy.Dispose(); $source.Dispose(); $original.Dispose()
        "layout_entries=$dropped"
        $plan.Generated[$zipName] = $buffer.ToArray()
        $plan.Files[$zipName] = Get-WdPythonHash $plan.Generated[$zipName]
        try { Install-WdCapacityPythonRuntime -Plan $plan -Release $env:WD_RELEASE; 'installed' }
        catch { 'refused: ' + $_.Exception.Message }
    """, WD_PYTHON=source, WD_RELEASE=release)
    assert proc.returncode == 0, proc.stderr
    if minor >= 14:
        lines = proc.stdout.splitlines()
        assert lines[0] == "layout_entries=1" and len(lines) == 2
        # The original reason comes first; a missing module is not reported as a path-length problem.
        assert lines[1].startswith("refused: Private Python failed its isolated stdlib and SQLite self-check (exit 0x00000001: ")
        assert "too long" not in lines[1]
        assert not list(release.iterdir())
    else:
        # Before 3.14 _ctypes lays Structures out in C: there is no module to drop.
        assert proc.stdout.splitlines() == ["layout_entries=0", "installed"]


@pytest.mark.parametrize("host", HOSTS or [None])
def test_stage_directory_has_the_published_python_path_length(tmp_path, host):
    """The self-check runs at the published path length, and a direct call stages no deeper than python."""
    if not host:
        pytest.skip("Windows PowerShell unavailable")
    release = tmp_path / ".release-0123456789abcdef0123456789abcdef"
    release.mkdir()
    proc = powershell(host, """
        $release = $env:WD_RELEASE
        foreach ($extra in 0, 1, 40, 150) {
            $published = Join-Path (Split-Path $release -Parent) ('r' * (($release | Split-Path -Leaf).Length + $extra))
            $first = New-WdPythonStage $release $published
            $second = New-WdPythonStage $release $published
            $locked = (Test-Path -LiteralPath ($first.Path + '.lock')) -and (Test-Path -LiteralPath ($second.Path + '.lock'))
            "$extra $($first.Path.Length -eq (Join-Path $published 'python').Length) $($first.Path -cne $second.Path) $locked"
            foreach ($stage in $first, $second) { $stage.Lock.Dispose(); [IO.Directory]::Delete($stage.Path) }
        }
        $short = New-WdPythonStage $release $release
        "default $($short.Path.Length - $release.Length)"
        $short.Lock.Dispose(); [IO.Directory]::Delete($short.Path)
        "left $(@(Get-ChildItem -LiteralPath $release -Force).Count)"
    """, WD_RELEASE=release)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [
        "0 True True True", "1 True True True", "40 True True True", "150 True True True", "default 7", "left 0"]


@pytest.mark.parametrize("host", HOSTS or [None])
def test_stage_reservation_never_reuses_an_existing_or_locked_name(tmp_path, host):
    if not host:
        pytest.skip("Windows PowerShell unavailable")
    release = tmp_path / "release"
    (release / ".taken").mkdir(parents=True)
    proc = powershell(host, """
        $global:names = [Collections.Generic.Queue[string]]::new()
        function Get-WdPythonStageCandidate([int]$Length) { $global:names.Dequeue() }
        foreach ($name in '.taken', '.free1', '.free1', '.free2') { $global:names.Enqueue($name) }
        $first = New-WdPythonStage $env:WD_RELEASE $env:WD_RELEASE
        $second = New-WdPythonStage $env:WD_RELEASE $env:WD_RELEASE
        (Split-Path $first.Path -Leaf) + ' ' + (Split-Path $second.Path -Leaf)
        $first.Lock.Dispose(); $second.Lock.Dispose()
        (@(Get-ChildItem -LiteralPath $env:WD_RELEASE -Force -Filter '*.lock').Count)
        foreach ($i in 1..32) { $global:names.Enqueue('.taken') }
        try { [void](New-WdPythonStage $env:WD_RELEASE $env:WD_RELEASE); 'reserved' } catch { 'refused: ' + $_.Exception.Message }
    """, WD_RELEASE=release)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [".free1 .free2", "0", "refused: Could not reserve a private Python stage directory"]
    assert sorted(p.name for p in release.iterdir()) == [".free1", ".free2", ".taken"]
    assert not list((release / ".taken").iterdir())


def test_installer_stages_python_at_the_published_release_length():
    text = (ROOT / "ops/windows/reboot/Install-WdCapacityObserver.ps1").read_text(encoding="utf-8")
    assert "Install-WdCapacityPythonRuntime -Plan $runtimePlan -Release $staging -PublishedRelease $release" in text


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
