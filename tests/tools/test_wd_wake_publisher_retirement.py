# SPDX-License-Identifier: Apache-2.0
"""Hand the wake publisher over between private fleet runs on both Windows PowerShell hosts.

The fixture wrapper runs the real publisher inside a temporary handshake root and can
release a bootstrap child and publisher independently. Launchers that die are separate
processes of this rig.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest


ROOT = Path(__file__).resolve().parents[2]
LIFECYCLE = ROOT / "ops/windows/reboot/WdWakePublisherLifecycle.ps1"
HELPER = ROOT / "ops/windows/reboot/WdWakePublisherRetirement.ps1"

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows publisher retirement")

WRAPPER = r"""
param([string]$Tool, [switch]$VerifyPackage, [string[]]$ToolArguments)
if ($Tool -cne 'tools/wd_wake_first_publication.py' -or !$VerifyPackage -or $ToolArguments.Count -ne 5 -or
    $ToolArguments[0] -cne '--run-directory' -or $ToolArguments[4] -cne '--follow') {
    throw 'Fixture wrapper received the wrong invocation'
}
$run = $ToolArguments[1]
if (Test-Path -LiteralPath (Join-Path $run 'fixture-fail')) { throw 'Fixture wrapper failed before the publisher' }
if (Test-Path -LiteralPath (Join-Path $run 'fixture-wait')) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while (!(Test-Path -LiteralPath (Join-Path $run 'fixture-go'))) {
        if ($clock.ElapsedMilliseconds -gt 40000) { throw 'Fixture gate timed out' }
        Start-Sleep -Milliseconds 50
    }
}
$modePath = Join-Path $run 'fixture-publisher-mode'
if (Test-Path -LiteralPath $modePath) {
    $mode = [IO.File]::ReadAllText($modePath)
    if ($mode -ceq 'leave-ready') {
        $arguments = @('-B', $env:WD_FIXTURE_READY_PUBLISHER, $run, $ToolArguments[3])
    } elseif ($mode -ceq 'follow') {
        $arguments = @('-B', $env:WD_FIXTURE_PUBLISHER) + $ToolArguments
    } else {
        throw 'Unknown fixture publisher mode'
    }
    $quoted = @($arguments | ForEach-Object { '"' + $_ + '"' })
    $publisher = Start-Process -FilePath $env:WD_FIXTURE_PYTHON -WindowStyle Hidden -PassThru -ArgumentList $quoted
    try {
        $clock = [Diagnostics.Stopwatch]::StartNew()
        while (!(Test-Path -LiteralPath (Join-Path $run 'fixture-exit-child'))) {
            if ($clock.ElapsedMilliseconds -gt 40000) { throw 'Fixture child exit gate timed out' }
            Start-Sleep -Milliseconds 50
        }
        if ($mode -ceq 'leave-ready' -and (!$publisher.WaitForExit(20000) -or $publisher.ExitCode -ne 0)) {
            throw 'Fixture publisher did not exit after its completed publication'
        }
    } finally { $publisher.Dispose() }
    # The bootstrap reads LASTEXITCODE, which Start-Process does not set.
    $global:LASTEXITCODE = 0
    return
}
& $env:WD_FIXTURE_PYTHON -B $env:WD_FIXTURE_PUBLISHER @ToolArguments
"""

READY_PUBLISHER = r"""
import os
from pathlib import Path
import runpy
import sys
import time

run, log = map(Path, sys.argv[1:])
publish_first = runpy.run_path(os.environ["WD_FIXTURE_PUBLISHER"])["publish_first"]
publish_first(run, log)

# Remain observable as the real writer of the ready record until the fixture
# permits exit. A one-shot publication leaves that record at ready.
exit_requested = run / "fixture-exit-child"
deadline = time.monotonic() + 40
while not exit_requested.exists():
    if time.monotonic() >= deadline:
        raise TimeoutError("fixture publisher exit gate timed out")
    time.sleep(0.05)
"""

PRELUDE = r"""
$ErrorActionPreference = 'Stop'
. $env:WD_FIXTURE_LIFECYCLE
. $env:WD_FIXTURE_HELPER
$root = $env:WD_FIXTURE_ROOT
function New-Run([string]$Name, [switch]$Gated, [string]$PublisherMode) {
    $directory = Join-Path $root $Name
    [void][IO.Directory]::CreateDirectory($directory)
    [IO.File]::WriteAllText((Join-Path $directory 'wake-fleet.json'), (@{schema='wd.wake-fleet.v1'; fleet_run_id=$Name} | ConvertTo-Json -Compress))
    [IO.File]::WriteAllText((Join-Path $directory 'wake-log-generation.json'), ('{"generation":"' + [guid]::NewGuid().ToString('N') + '"}'))
    if ($Gated) { [IO.File]::WriteAllText((Join-Path $directory 'fixture-wait'), 'x') }
    if ($PublisherMode) { [IO.File]::WriteAllText((Join-Path $directory 'fixture-publisher-mode'), $PublisherMode) }
}
# Fault injection for a child that fails before it invokes the wrapper. The launcher checks the
# pinned wrapper and closes it, then asks for the next pin; at that request, and only inside
# Start-WdWakePublisher, the wrapper is changed or opened for writing, so the launcher's check
# has passed and the child's own check of the same file cannot.
$wrapperPath = Join-Path $env:WD_FIXTURE_BUNDLE 'Invoke-WdBridgePython.ps1'
$wrapperBytes = [IO.File]::ReadAllBytes($wrapperPath)
$originalPin = ${function:Get-WdWakePublisherPin}
$breakWrapper = ''
$wrapperHandle = $null
function Get-WdWakePublisherPin {
    param($Manifest, [string]$RelativePath)
    $value = & $originalPin $Manifest $RelativePath
    if ($script:breakWrapper -and $RelativePath -like '*wd_wake_waiter_lease.ps1' -and
        (Get-PSCallStack)[1].Command -ceq 'Start-WdWakePublisher') {
        if ($script:breakWrapper -ceq 'locked') { $script:wrapperHandle = [IO.File]::Open($wrapperPath, 'Open', 'ReadWrite', 'ReadWrite') }
        else { [IO.File]::AppendAllText($wrapperPath, ' ') }
        $script:breakWrapper = ''
    }
    return $value
}
function Restore-Wrapper {
    if ($null -ne $script:wrapperHandle) { $script:wrapperHandle.Dispose(); $script:wrapperHandle = $null }
    [IO.File]::WriteAllBytes($wrapperPath, $wrapperBytes)
}
function Start-Run([string]$Name, $Observed, [int]$Retire = 20000, [int]$Lock = 20000) {
    Start-WdWakePublisherAfterRetirement -HandshakeRoot $root -BundleRoot $env:WD_FIXTURE_BUNDLE `
        -ExpectedManifestHash $env:WD_FIXTURE_ANCHOR -FleetDirectory (Join-Path $root $Name) -LogPath $env:WD_FIXTURE_LOG `
        -ObservedOwner $Observed -RetireTimeoutMilliseconds $Retire -LockTimeoutMilliseconds $Lock
}
function Owner { Get-WdWakePublisherOwner -HandshakeRoot $root }
function Ready($Result) {
    $seen = Wait-WdWakePublisherReady -Session $Result.Session -TimeoutMilliseconds 20000
    if ($seen.State -cne 'ready') { throw ('publisher not ready: ' + ($seen | ConvertTo-Json -Compress -Depth 3)) }
}
function Close-Run($Result) {
    $closed = Close-WdWakePublisherOwner -HandshakeRoot $root -Session $Result.Session -TimeoutMilliseconds 20000 -LockTimeoutMilliseconds 20000
    if ($closed.State -cne 'stopped' -or !$closed.Recorded) { throw ('close: ' + ($closed | ConvertTo-Json -Compress -Depth 2)) }
}
function State([string]$Name) {
    $path = Join-Path $root "$Name\wake-index\state.json"
    for ($i = 0; $i -lt 40; $i++) {
        if (!(Test-Path -LiteralPath $path)) { return '' }
        try { return [string](Read-WdWakePublisherJson $path 4096).state } catch { Start-Sleep -Milliseconds 25 }
    }
    throw "state record of $Name cannot be read"
}
function Marker([string]$Name) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $digest = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Name)) } finally { $sha.Dispose() }
    return Test-Path -LiteralPath (Join-Path $root ("$Name\wake-stop-" + [BitConverter]::ToString($digest).Replace('-', '')))
}
function Started([string]$Name) { return Test-Path -LiteralPath (Join-Path $root "$Name\wake-publisher.owner") }
function Expect($Result, [string]$State, [string]$Proof, [string]$Detail = '') {
    $line = "-> $($Result.State) proof=$($Result.Proof) previous=$($Result.PreviousRunId) detail=$($Result.Detail)"
    [Console]::Out.WriteLine($line)
    if ($Result.State -cne $State -or [string]$Result.Proof -cne $Proof -or $Result.Detail -notmatch $Detail -or
        (($State -ceq 'started') -ne ($null -ne $Result.Session))) { throw "expected $State $Proof $Detail, got $line" }
}
# A launcher of this rig in its own process and console. It ends without closing anything.
function Start-Launcher([string]$Name, [string]$Body) {
    $path = Join-Path $env:WD_FIXTURE_BASE "launcher-$Name.ps1"
    $text = $env:WD_FIXTURE_PRELUDE + "`n`$resultPath = '" + $path.Replace("'", "''") + ".result'`n" +
        "function Result(`$value) { [IO.File]::WriteAllText(`$resultPath, (`$value | ConvertTo-Json -Compress)) }`n" +
        "try {`n" + $Body + "`n} catch { [IO.File]::WriteAllText(`$resultPath + '.error', [string]`$_); exit 1 }`n"
    [IO.File]::WriteAllText($path, $text)
    $exe = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    return Start-Process -FilePath $exe -WindowStyle Hidden -PassThru -ArgumentList @(
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $path + '"'))
}
function Wait-Launcher($Process, [string]$Name) {
    if (!$Process.WaitForExit(60000)) { throw "launcher $Name did not end" }
    $path = Join-Path $env:WD_FIXTURE_BASE "launcher-$Name.ps1.result"
    if (Test-Path -LiteralPath ($path + '.error')) { throw ("launcher ${Name}: " + [IO.File]::ReadAllText($path + '.error')) }
    return [IO.File]::ReadAllText($path) | ConvertFrom-Json
}
"""


EXIT = "\nexit 0\n"


@pytest.fixture(params=["powershell.exe", "pwsh.exe"])
def host(request):
    executable = shutil.which(request.param)
    if not executable:
        pytest.skip(f"{request.param} unavailable")
    return executable


@pytest.fixture
def rig(tmp_path):
    base = tmp_path / "space's"
    bundle, root = base / ("1" * 40), base / "handshake root"
    root.mkdir(parents=True)
    package = bundle / "tools-bootstrap/tools"
    package.mkdir(parents=True)
    (bundle / "Invoke-WdBridgePython.ps1").write_text(WRAPPER, encoding="ascii")
    for name in ("wd_wake_waiter_lease.ps1", "wd_wake_guard.ps1"):
        shutil.copyfile(ROOT / "tools" / name, package / name)
    files = {
        file.relative_to(bundle).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
        for file in bundle.rglob("*") if file.is_file()
    }
    manifest = json.dumps({"schema_version": 1, "source_commit": bundle.name, "files": files})
    (bundle / "deployment-manifest.json").write_text(manifest, encoding="ascii")
    log = base / "operator's log.jsonl"
    log.write_bytes(b'{"type":"fixture"}\n')
    ready_publisher = base / "ready-publisher.py"
    ready_publisher.write_text(READY_PUBLISHER, encoding="ascii")
    return {
        **os.environ,
        "WD_FIXTURE_BASE": str(base), "WD_FIXTURE_ROOT": str(root), "WD_FIXTURE_LOG": str(log),
        "WD_FIXTURE_BUNDLE": str(bundle),
        "WD_FIXTURE_ANCHOR": hashlib.sha256(manifest.encode("ascii")).hexdigest(),
        "WD_FIXTURE_PYTHON": sys.executable,
        "WD_FIXTURE_PUBLISHER": str(ROOT / "tools/wd_wake_first_publication.py"),
        "WD_FIXTURE_READY_PUBLISHER": str(ready_publisher),
        "WD_FIXTURE_LIFECYCLE": str(LIFECYCLE), "WD_FIXTURE_HELPER": str(HELPER),
        "WD_FIXTURE_PRELUDE": PRELUDE,
    }


def invoke(host, rig, script, *, left_as_found=()):
    """Run one driver script, then end every publisher of the rig through its own stop marker."""
    root = Path(rig["WD_FIXTURE_ROOT"])
    try:
        result = subprocess.run(
            [host, "-NoProfile", "-NonInteractive", "-Command", PRELUDE + script + EXIT],
            cwd=ROOT, env=rig, capture_output=True, text=True, timeout=180,
        )
    finally:
        runs = [entry for entry in root.iterdir() if entry.is_dir()]
        for run in runs:
            (run / ("wake-stop-" + hashlib.sha256(run.name.encode()).hexdigest().upper())).touch()
            (run / "fixture-go").touch()
            if (run / "fixture-publisher-mode").exists():
                (run / "fixture-exit-child").touch()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            words = {}
            for run in runs:
                state = run / "wake-index" / "state.json"
                if ((run / "wake-publisher.owner").exists() and run.name not in left_as_found
                        and not run.name.startswith("case ")):
                    try:
                        words[run.name] = json.loads(state.read_text(encoding="utf-8")).get("state")
                    except (OSError, ValueError):
                        words[run.name] = None
            if all(word == "stopped" for word in words.values()):
                break
            time.sleep(0.1)
    print(result.stdout)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert all(word == "stopped" for word in words.values()), words


def test_prior_boot_retires_an_owner_without_a_publisher_state(host, rig):
    invoke(host, rig, r"""
$machine = [guid]::NewGuid().ToString('N')
$first = "$machine/$([guid]::NewGuid().ToString('N'))"
$second = "$machine/$([guid]::NewGuid().ToString('N'))"
$foreign = "$([guid]::NewGuid().ToString('N'))/$([guid]::NewGuid().ToString('N'))"
function Get-WdWakePublisherBootIdentity { $script:boot }
New-Run 'case previous'
$dir = Join-Path $root 'case previous'
$gen = Get-WdWakePublisherGeneration $dir 'case previous'
[IO.File]::WriteAllBytes((Join-Path $dir 'wake-publisher.owner'), [byte[]]@())
foreach ($state in 'reserved', 'active') {
    $script:boot = $first
    $child = $null
    $ticks = $null
    if ($state -ceq 'active') {
        # An unrelated process can reuse a previous boot's PID. Never signal that PID.
        $child = $PID
        $ticks = [string]([Diagnostics.Process]::GetCurrentProcess().StartTime.ToUniversalTime().Ticks)
    }
    Write-WdWakeOwnerRecord $root 'case previous' $gen $state $child $ticks
    $owner = Owner
    foreach ($script:boot in @($first, $foreign, $null, "$machine/", "$machine/$('0' * 32)")) {
        if ((Get-WdWakeRetirementProof $dir $owner).Proof) { throw "ambiguous boot retired $state owner" }
    }
    $script:boot = $second
    $seen = Get-WdWakeRetirementProof $dir $owner
    if ($seen.Proof -cne 'previous_boot') { throw "previous boot remained pending: $state ($($seen.Detail))" }
}
""")


@pytest.mark.parametrize("old_directory_exists", [False, True])
def test_prior_boot_recovers_missing_metadata_without_writing_old_run(host, rig, old_directory_exists):
    invoke(host, rig, "$directoryExists = $" + str(old_directory_exists).lower() + "\n" + r"""
$machine = [guid]::NewGuid().ToString('N')
$first = "$machine/$([guid]::NewGuid().ToString('N'))"
$second = "$machine/$([guid]::NewGuid().ToString('N'))"
function Get-WdWakePublisherBootIdentity { $script:boot }
$name = 'case previous'
$dir = Join-Path $root $name
$gen = [guid]::NewGuid().ToString('N')
if ($directoryExists) {
    [void][IO.Directory]::CreateDirectory($dir)
    [IO.File]::WriteAllText((Join-Path $dir 'wake-fleet.json'), (@{schema='wd.wake-fleet.v1'; fleet_run_id=$name} | ConvertTo-Json))
}
New-Run 'case fresh'
$script:boot = $first
Write-WdWakeOwnerRecord $root $name $gen 'reserved' $null $null
$owner = Owner
foreach ($script:boot in @($first, $null, "$([guid]::NewGuid().ToString('N'))/$([guid]::NewGuid().ToString('N'))")) {
    Expect (Start-Run 'case fresh' $owner 0) refused '' 'previous run'
    if (!(Test-WdWakeOwnerUnchanged (Owner) $owner)) { throw 'unproven handoff changed the owner' }
}
$script:boot = $second
$ownerPath = Join-Path $root 'wake-publisher-owner.json'
$saved = [IO.File]::ReadAllBytes($ownerPath)
$invalid = Owner
$invalid.written_utc = 'unknown'
[IO.File]::WriteAllText($ownerPath, ($invalid | ConvertTo-Json -Compress))
Expect (Start-Run 'case fresh' (Owner) 0) refused '' 'previous run'
[IO.File]::WriteAllBytes($ownerPath, $saved)
$indexDir = Join-Path $dir 'wake-index'
if ($directoryExists) {
    [void][IO.Directory]::CreateDirectory($indexDir)
    $statePath = Join-Path $indexDir 'state.json'
    $state = @{schema='wd.wake-index-state.v1'; state='ready'; fleet_run_id=$name; generation=[guid]::NewGuid().ToString('N')}
    [IO.File]::WriteAllText($statePath, ($state | ConvertTo-Json))
    Expect (Start-Run 'case fresh' $owner 0) refused '' 'index state'
    $state.generation = $gen
    [IO.File]::WriteAllText($statePath, ($state | ConvertTo-Json))
}
$next = Start-Run 'case fresh' $owner 0
Expect $next started previous_boot
if ($directoryExists) {
    if (@([IO.Directory]::GetFileSystemEntries($dir)).Count -ne 2 -or
        @([IO.Directory]::GetFileSystemEntries($indexDir)).Count -ne 1) { throw 'old directory changed' }
} elseif ([IO.Directory]::Exists($dir)) { throw 'old directory was recreated' }
Ready $next
Close-Run $next
""")


def test_legacy_owner_is_witnessed_atomically_before_cross_boot_recovery(host, rig):
    invoke(host, rig, r"""
$machine = [guid]::NewGuid().ToString('N')
$first = "$machine/$([guid]::NewGuid().ToString('N'))"
$second = "$machine/$([guid]::NewGuid().ToString('N'))"
function Get-WdWakePublisherBootIdentity { $script:boot }
New-Run 'case legacy'
New-Run 'case fresh'
$dir = Join-Path $root 'case legacy'
$gen = Get-WdWakePublisherGeneration $dir 'case legacy'
$path = Join-Path $root 'wake-publisher-owner.json'
$legacy = [ordered]@{schema='wd.wake-publisher-owner.v1'; state='reserved'; fleet_run_id='case legacy'
    generation=$gen; child_pid=$null; child_start_ticks=$null; written_utc='2001-01-01T00:00:00.0000000Z'}
$legacyJson = $legacy | ConvertTo-Json -Compress
[IO.File]::WriteAllText($path, $legacyJson)
[IO.File]::WriteAllBytes((Join-Path $dir 'wake-publisher.owner'), [byte[]]@())
$observed = Owner
$script:boot = $null
Expect (Start-Run 'case fresh' $observed 0) retirement_pending '' 'reserved'
if ([IO.File]::ReadAllText($path) -cne $legacyJson) { throw 'unavailable identity rewrote owner' }
# An interrupted witness write leaves the canonical legacy owner intact. Ignore stray temp bytes.
[IO.File]::WriteAllText((Join-Path $root 'wake-publisher-owner.interrupted.tmp'), '{"boot_identity":"')
$script:boot = $first
Expect (Start-Run 'case fresh' $observed 0) retirement_pending '' 'reserved'
$witnessed = Owner
if ($witnessed.boot_identity -cne $first -or $witnessed.generation -cne $gen -or
    $witnessed.state -cne 'reserved' -or $witnessed.fleet_run_id -cne 'case legacy') { throw 'bad legacy witness' }
Expect (Start-Run 'case fresh' $witnessed 0) retirement_pending '' 'reserved'
if ((Owner).written_utc -cne $witnessed.written_utc -or (Started 'case fresh')) { throw 'same boot started over legacy owner' }
$script:boot = $second
Expect (Start-Run 'case fresh' $observed 0) refused '' 'not the one this launcher observed'
$next = Start-Run 'case fresh' $witnessed 0
Expect $next started previous_boot
Ready $next
if ((Owner).boot_identity -cne $second) { throw 'fresh run used the retired owner identity' }
New-Run 'case later'
Expect (Start-Run 'case later' $witnessed 0) refused '' 'not the one this launcher observed'
Close-Run $next
""")


def test_native_boot_identity_is_stable_across_powershell_processes(host, rig):
    script = f". '{HELPER}'; Get-WdWakePublisherBootIdentity"
    ids = [subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-Command", script], env=rig,
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip() for _ in range(2)]
    import uuid
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                        0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        machine = uuid.UUID(winreg.QueryValueEx(key, "MachineGuid")[0]).hex
    host_id, boot_id = ids[0].split("/")
    assert host_id == machine and uuid.UUID(boot_id).int and ids[0] == ids[1]


def test_one_launcher_hands_over_between_its_runs(host, rig):
    invoke(host, rig, r"""
if ($null -ne (Owner)) { throw 'owner before any start' }
New-Run 'run a'
$a = Start-Run 'run a' $null 0
Expect $a started ''
Ready $a
$owner = Owner
if ($owner.fleet_run_id -cne 'run a' -or $owner.state -cne 'active' -or $null -eq $owner.child_pid -or
    $owner.child_pid -ne (Get-WdWakePublisherOwnedRun $a.Session).Process.Id) { throw 'owner record does not name the child' }
$again = Start-Run 'run a' $owner 0
if ($again.State -cne 'started' -or ![object]::ReferenceEquals($again.Session, $a.Session)) { throw 'the owning launcher did not get its session back' }

# The next run: the previous publisher ends through its own marker and says so.
New-Run 'run b'
$b = Start-Run 'run b' $owner
Expect $b started stopped
if ($b.PreviousRunId -cne 'run a' -or (State 'run a') -cne 'stopped' -or !(Marker 'run a') -or (Marker 'run b')) { throw 'handoff' }
if (!(Get-WdWakePublisherOwnedRun $a.Session).Process.WaitForExit(20000)) { throw 'previous child still running' }
Ready $b
if ((Owner).fleet_run_id -cne 'run b') { throw 'owner not switched' }

# An orderly close is recorded, and the start after it has nothing to wait for.
Close-Run $b
$owner = Owner
if ($owner.fleet_run_id -cne 'run b' -or $owner.state -cne 'retired') { throw 'close not recorded' }
New-Run 'run c'
$c = Start-Run 'run c' $owner 0
Expect $c started recorded
Ready $c
Close-Run $c
try { $null = Close-WdWakePublisherOwner -HandshakeRoot $root -Session ([pscustomobject]@{}) -TimeoutMilliseconds 0 -LockTimeoutMilliseconds 0; throw 'foreign session closed' }
catch { if ($_.Exception.Message -notlike '*not owned*') { throw } }
""")


def test_a_launcher_that_died_leaves_a_publisher_the_next_start_retires(host, rig):
    invoke(host, rig, r"""
New-Run 'run a'
$launcher = Start-Launcher 'a' @'
$r = Start-Run 'run a' $null 0
Ready $r
Result @{state=$r.State}
'@
if ((Wait-Launcher $launcher 'a').state -cne 'started') { throw 'first launcher' }
$owner = Owner
if ($owner.fleet_run_id -cne 'run a' -or $owner.state -cne 'active' -or (State 'run a') -cne 'ready') { throw 'orphan publisher expected' }

# A launcher that observed no owner does not touch this one.
New-Run 'run x'
$x = Start-Run 'run x' $null
Expect $x refused '' 'not the one this launcher observed'
if ((Marker 'run a') -or (Started 'run x') -or (Owner).fleet_run_id -cne 'run a') { throw 'refusal changed something' }

# With the observed owner: marker, the orphan says stopped, the new run starts.
New-Run 'run b'
$b = Start-Run 'run b' $owner
Expect $b started stopped
if ((State 'run a') -cne 'stopped') { throw 'previous publisher not stopped' }
Ready $b
Close-Run $b
""")


def test_a_previous_publisher_that_is_gone_is_proven_by_both_identities(host, rig):
    invoke(host, rig, r"""
function Observed-Publisher([string]$Name, $Child) {
    $state = Read-WdWakePublisherJson (Join-Path $root "$Name/wake-index/state.json") 4096
    $record = Owner
    if ($state.state -cne 'ready' -or $state.publisher_pid -eq $Child.Id -or $Child.HasExited -or
        $record.child_pid -ne $Child.Id -or $record.child_start_ticks -cne [string]$Child.StartTime.ToUniversalTime().Ticks) {
        throw 'Fixture did not observe a distinct publisher and its recorded live bootstrap child'
    }
    return [Diagnostics.Process]::GetProcessById([int]$state.publisher_pid)
}
function Request-ChildExit([string]$Name, $Child) {
    [IO.File]::WriteAllText((Join-Path $root "$Name/fixture-exit-child"), 'x')
    if (!$Child.WaitForExit(20000) -or $Child.ExitCode -ne 0) { throw 'Fixture child did not exit normally' }
}

# The published record stays ready after the one-shot writer and bootstrap child exit.
New-Run 'run a' -PublisherMode leave-ready
$a = Start-Run 'run a' $null 0
Expect $a started ''
Ready $a
$owner = Owner
$child = (Get-WdWakePublisherOwnedRun $a.Session).Process
$publisher = Observed-Publisher 'run a' $child
try {
    if ($publisher.HasExited) { throw 'The ready publisher must first be observed alive' }
    Request-ChildExit 'run a' $child
    if (!$publisher.HasExited) { throw 'The publisher did not exit after the fixture signal' }
} finally { $publisher.Dispose() }
if ((State 'run a') -cne 'ready') { throw 'the record of the ended publisher should still say ready' }
New-Run 'run b' -PublisherMode follow
$b = Start-Run 'run b' $owner 3000
Expect $b started gone
if (!(Marker 'run a')) { throw 'marker not written' }
Ready $b

# The child of this run ends, its publisher lives on: a child that is gone is no proof.
$child = (Get-WdWakePublisherOwnedRun $b.Session).Process
$publisher = Observed-Publisher 'run b' $child
try {
    Request-ChildExit 'run b' $child
    if ($publisher.HasExited) { throw 'The follow publisher must outlive the fixture child' }
} finally { $publisher.Dispose() }
$owner = Owner
$seen = Get-WdWakeRetirementProof (Join-Path $root 'run b') $owner
[Console]::Out.WriteLine("child gone, publisher alive -> proof=$($seen.Proof) detail=$($seen.Detail)")
if ($seen.Proof -or $seen.Detail -notmatch 'publisher process is present') { throw 'a missing child was taken as proof' }
New-Run 'run c'
$c = Start-Run 'run c' $owner
Expect $c started stopped
Ready $c
Close-Run $c
""", left_as_found=("run a",))


def test_unavailable_child_identity_keeps_the_publisher_reserved(host, rig):
    invoke(host, rig, r"""
$script:fixtureStarts = 0
$script:fixtureStops = 0
$script:fixtureSession = [pscustomobject]@{}
$script:fixtureProcess = [pscustomobject]@{Id=7348}
$script:fixtureProcess | Add-Member ScriptProperty StartTime {
    throw [InvalidOperationException]::new('Fixture child already exited')
}
function Start-WdWakePublisher {
    param($BundleRoot, $ExpectedManifestHash, $FleetDirectory, $LogPath)
    $script:fixtureStarts++
    [IO.File]::WriteAllText((Join-Path $FleetDirectory 'wake-publisher.owner'), 'fixture')
    return $script:fixtureSession
}
function Get-WdWakePublisherOwnedRun {
    param($Session)
    if (![object]::ReferenceEquals($Session, $script:fixtureSession)) { throw 'Wrong fixture session' }
    return [pscustomobject]@{Process=$script:fixtureProcess}
}
function Stop-WdWakePublisher {
    param($Session, $TimeoutMilliseconds)
    if (![object]::ReferenceEquals($Session, $script:fixtureSession) -or $TimeoutMilliseconds -ne 0) {
        throw 'Wrong fixture stop request'
    }
    $script:fixtureStops++
    throw [InvalidOperationException]::new('Fixture stop observation unavailable')
}

New-Run 'case unavailable'
$result = Start-Run 'case unavailable' $null 0
Expect $result retirement_pending '' 'child identity is unavailable'
$owner = Owner
if ($owner.state -cne 'reserved' -or $null -ne $owner.child_pid -or
    $null -ne $owner.child_start_ticks -or $script:fixtureStarts -ne 1 -or $script:fixtureStops -ne 1) {
    throw 'Missing metadata must leave the existing reservation in place'
}
Expect (Start-Run 'case unavailable' $owner 0) refused '' 'this run was used before'
New-Run 'case next'
Expect (Start-Run 'case next' $owner 0) retirement_pending '' 'start was not recorded'
if ($script:fixtureStarts -ne 1 -or (Started 'case next') -or !(Marker 'case unavailable')) {
    throw 'An unresolved reservation must prevent a second publisher'
}

# A later stopped record provides independent evidence for the original run.
$index = Join-Path $root 'case unavailable/wake-index'
[void][IO.Directory]::CreateDirectory($index)
[IO.File]::WriteAllText((Join-Path $index 'state.json'), (@{
    schema='wd.wake-index-state.v1'; fleet_run_id=$owner.fleet_run_id
    generation=$owner.generation; state='stopped'
} | ConvertTo-Json -Compress))
$script:fixtureProcess = [pscustomobject]@{Id=7349; StartTime=[datetime]::UtcNow}
Expect (Start-Run 'case next' $owner 0) started stopped
$replacement = Owner
if ($script:fixtureStarts -ne 2 -or $replacement.state -cne 'active' -or $replacement.child_pid -ne 7349) {
    throw 'The verified handoff did not record the replacement'
}
""")


def test_existing_active_record_without_child_identity_is_not_success(host, rig):
    invoke(host, rig, r"""
New-Run 'case existing'
$directory = Join-Path $root 'case existing'
$generation = Get-WdWakePublisherGeneration $directory 'case existing'
Write-WdWakeOwnerRecord $root 'case existing' $generation 'active' $null $null
$script:fixtureStarts = 0
function Start-WdWakePublisher {
    param($BundleRoot, $ExpectedManifestHash, $FleetDirectory, $LogPath)
    $script:fixtureStarts++
    return [pscustomobject]@{}
}
Expect (Start-Run 'case existing' (Owner) 0) retirement_pending '' 'child identity'
if ($script:fixtureStarts -ne 0 -or (Owner).state -cne 'active') {
    throw 'An existing owner with unknown identity must not be re-used or rewritten'
}
""")


def test_reserved_runs_are_retired_only_when_no_child_can_exist(host, rig):
    invoke(host, rig, r"""
# Reserved, and the lifecycle helper never reached process creation: proven, and refused for good.
New-Run 'run a'
Write-WdWakeOwnerRecord $root 'run a' (Get-WdWakePublisherGeneration (Join-Path $root 'run a') 'run a') 'reserved' $null $null
$owner = Owner
New-Run 'run b'
$b = Start-Run 'run b' $owner 0
Expect $b started never
if (!(Marker 'run a')) { throw 'marker not written' }
try { $null = Start-WdWakePublisher -BundleRoot $env:WD_FIXTURE_BUNDLE -ExpectedManifestHash $env:WD_FIXTURE_ANCHOR -FleetDirectory (Join-Path $root 'run a') -LogPath $env:WD_FIXTURE_LOG; throw 'retired run started' }
catch { if ($_.Exception.Message -notlike '*fresh run directory*') { throw } }
Ready $b
Close-Run $b

# Reserved with the helper's owner file and no recorded child: nothing proves it either way.
New-Run 'run c'
Write-WdWakeOwnerRecord $root 'run c' (Get-WdWakePublisherGeneration (Join-Path $root 'run c') 'run c') 'reserved' $null $null
[IO.File]::WriteAllBytes((Join-Path $root 'run c\wake-publisher.owner'), [byte[]]@())
$owner = Owner
New-Run 'run d'
foreach ($attempt in 1, 2) {
    $d = Start-Run 'run d' $owner 400
    Expect $d retirement_pending '' 'reserved and its start was not recorded'
    if ((Started 'run d') -or (Owner).fleet_run_id -cne 'run c' -or !(Marker 'run c')) { throw 'pending changed the owner or started' }
}
# Its publisher's own last word arrives: now it is proven.
[void][IO.Directory]::CreateDirectory((Join-Path $root 'run c\wake-index'))
[IO.File]::WriteAllText((Join-Path $root 'run c\wake-index\state.json'), (@{schema='wd.wake-index-state.v1'; fleet_run_id='run c'; generation=$owner.generation; publisher_pid=1; state='stopped'} | ConvertTo-Json -Compress))
$d = Start-Run 'run d' $owner 0
Expect $d started stopped
Ready $d
Close-Run $d

# A start that throws leaves the run reserved, and the next start does not assume there is no child.
$owner = Owner
New-Run 'run e'
[void][IO.Directory]::CreateDirectory((Join-Path $root 'run e\wake-index'))
try { $null = Start-Run 'run e' $owner 0; throw 'start with leftovers accepted' }
catch { if ($_.Exception.Message -notlike '*fresh run directory*') { throw } }
$owner = Owner
if ($owner.fleet_run_id -cne 'run e' -or $owner.state -cne 'reserved') { throw 'a thrown start was not left reserved' }
$same = Start-Run 'run e' $owner 0
Expect $same refused '' 'used before'
New-Run 'run f'
$f = Start-Run 'run f' $owner 300
Expect $f retirement_pending '' 'reserved and its start was not recorded'
if (Started 'run f') { throw 'started over an unresolved run' }
""")


def test_a_live_previous_child_keeps_the_start_pending_and_the_lock_serializes(host, rig):
    invoke(host, rig, r"""
New-Run 'run a' -Gated
$a = Start-Run 'run a' $null 0
Expect $a started ''
$owner = Owner
New-Run 'run b'
$b = Start-Run 'run b' $owner 600
Expect $b retirement_pending '' 'the previous publisher child is present'
if ((Started 'run b') -or (Owner).fleet_run_id -cne 'run a' -or !(Marker 'run a')) { throw 'pending changed the owner or started' }

# Another launcher inside its transition: busy, nothing done.
$held = [IO.File]::Open((Join-Path $root 'wake-publisher-owner.lock'), 'Open', 'ReadWrite', 'None')
try {
    $busy = Start-Run 'run b' $owner 0 200
    Expect $busy busy '' 'another launcher'
    if (Started 'run b') { throw 'started while busy' }
} finally { $held.Dispose() }

# The previous child gets on, finds its marker and says stopped: the same call now starts.
[IO.File]::WriteAllText((Join-Path $root 'run a\fixture-go'), 'x')
$b = Start-Run 'run b' $owner
Expect $b started stopped
if (!(Get-WdWakePublisherOwnedRun $a.Session).Process.WaitForExit(20000)) { throw 'previous child still running' }
Ready $b
Close-Run $b
""")


def test_a_delayed_or_racing_start_cannot_retire_a_newer_owner(host, rig):
    invoke(host, rig, r"""
New-Run 'run a'
$a = Start-Run 'run a' $null 0
Ready $a
$seen = Owner
New-Run 'run b'
New-Run 'run c'
# The later launcher hands over first.
$c = Start-Run 'run c' $seen
Expect $c started stopped
Ready $c
# The delayed launcher still carries its old observation.
$b = Start-Run 'run b' $seen
Expect $b refused '' 'not the one this launcher observed'
if ((Marker 'run c') -or (Started 'run b') -or (Owner).fleet_run_id -cne 'run c' -or (State 'run c') -cne 'ready') { throw 'a newer owner was touched' }

# Two launchers of the rig observe the same owner and start at the same moment.
$body = @'
$mine = '{0}'
$seen = Owner
[IO.File]::WriteAllText((Join-Path $env:WD_FIXTURE_BASE ('observed-' + $mine)), 'x')
while (!(Test-Path -LiteralPath (Join-Path $env:WD_FIXTURE_BASE 'race-go'))) {{ Start-Sleep -Milliseconds 5 }}
$r = Start-Run ('run ' + $mine) $seen
if ($r.State -ceq 'started') {{ Ready $r }}
Result @{{state=$r.State; detail=$r.Detail; proof=$r.Proof}}
'@
New-Run 'run d'
New-Run 'run e'
$first = Start-Launcher 'd' ($body -f 'd')
$second = Start-Launcher 'e' ($body -f 'e')
for ($i = 0; $i -lt 1200 -and !((Test-Path -LiteralPath (Join-Path $env:WD_FIXTURE_BASE 'observed-d')) -and (Test-Path -LiteralPath (Join-Path $env:WD_FIXTURE_BASE 'observed-e'))); $i++) { Start-Sleep -Milliseconds 25 }
[IO.File]::WriteAllText((Join-Path $env:WD_FIXTURE_BASE 'race-go'), 'x')
$results = @{ d = (Wait-Launcher $first 'd'); e = (Wait-Launcher $second 'e') }
foreach ($name in 'd', 'e') { [Console]::Out.WriteLine("racing launcher $name -> $($results[$name].state) $($results[$name].detail)") }
$winners = @('d', 'e' | Where-Object { $results[$_].state -ceq 'started' })
$losers = @('d', 'e' | Where-Object { $results[$_].state -ceq 'refused' })
if ($winners.Count -ne 1 -or $losers.Count -ne 1) { throw 'expected exactly one start and one refusal' }
$winner = 'run ' + $winners[0]
$loser = 'run ' + $losers[0]
if ((Owner).fleet_run_id -cne $winner -or (State $winner) -cne 'ready' -or (Marker $winner) -or (Started $loser) -or
    (State 'run c') -cne 'stopped') { throw 'race left more or less than one publisher' }
# The launcher of the retired run closes late: its own child is over, the newer owner's record is not touched.
$before = [Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $root 'wake-publisher-owner.json')))
$late = Close-WdWakePublisherOwner -HandshakeRoot $root -Session $c.Session -TimeoutMilliseconds 20000 -LockTimeoutMilliseconds 20000
if ($late.State -cne 'stopped' -or $late.Recorded -or
    $before -cne [Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $root 'wake-publisher-owner.json')))) { throw 'a late close changed the newer owner' }
""")


def test_records_and_runs_that_do_not_add_up_are_refused_untouched(host, rig):
    invoke(host, rig, r"""
New-Run 'run a'
$generation = Get-WdWakePublisherGeneration (Join-Path $root 'run a') 'run a'
$path = Join-Path $root 'wake-publisher-owner.json'
New-Run 'run n'
function Refused([string]$Name, $Observed, [string]$Detail) {
    $before = [Convert]::ToBase64String([IO.File]::ReadAllBytes($path))
    $r = Start-Run 'run n' $Observed 0
    [Console]::Out.WriteLine("$Name -> $($r.State) $($r.Detail)")
    if ($r.State -cne 'refused' -or $r.Detail -notmatch $Detail -or (Started 'run n') -or (Marker 'run a') -or
        $before -cne [Convert]::ToBase64String([IO.File]::ReadAllBytes($path))) { throw "accepted or changed: $Name" }
}
$good = [ordered]@{schema='wd.wake-publisher-owner.v1'; fleet_run_id='run a'; generation=$generation; state='active'; child_pid=4; child_start_ticks='638000000000000000'; written_utc='2026-12-04T16:00:00.0000000Z'}
$unreadable = [ordered]@{
    'not JSON' = '{'
    'a list' = '[1]'
    'too large' = '{"pad":"' + ('a' * 5000) + '"}'
    'other schema' = { $c = [ordered]@{} + $good; $c.schema = 'wd.wake-publisher-owner.v2'; $c }
    'unknown state' = { $c = [ordered]@{} + $good; $c.state = 'not_started'; $c }
    'malformed boot witness' = { $c = [ordered]@{} + $good; $c.boot_identity = 'unknown'; $c }
    'zero boot identifier' = { $c = [ordered]@{} + $good; $c.boot_identity = ('b' * 32) + '/' + ('0' * 32); $c }
    'generation of another shape' = { $c = [ordered]@{} + $good; $c.generation = 'D' * 32; $c }
    'child number without a start time' = { $c = [ordered]@{} + $good; $c.child_start_ticks = $null; $c }
    'child number as text' = { $c = [ordered]@{} + $good; $c.child_pid = '4'; $c }
    'run name as a number' = { $c = [ordered]@{} + $good; $c.fleet_run_id = 7; $c }
}
foreach ($name in $unreadable.Keys) {
    $value = $unreadable[$name]
    [IO.File]::WriteAllText($path, $(if ($value -is [string]) { $value } else { (& $value) | ConvertTo-Json -Compress }))
    $failed = $false
    try { $null = Owner } catch { $failed = $true }
    if (!$failed) { throw "owner record read: $name" }
    Refused $name $null 'owner record: '
}
$inconsistent = [ordered]@{
    'a path as the run name' = { $c = [ordered]@{} + $good; $c.fleet_run_id = '..\run a'; $c }
    'a run that has no directory' = { $c = [ordered]@{} + $good; $c.fleet_run_id = 'run z'; $c }
    'a generation that is not the run''s' = { $c = [ordered]@{} + $good; $c.generation = 'e' * 32; $c }
}
foreach ($name in $inconsistent.Keys) {
    [IO.File]::WriteAllText($path, ((& $inconsistent[$name]) | ConvertTo-Json -Compress))
    Refused $name (Owner) 'previous run: '
}
# A fleet directory that is not directly under the handshake root is not a run of it.
[void][IO.Directory]::CreateDirectory((Join-Path $root 'run n\inner'))
try {
    $null = Start-WdWakePublisherAfterRetirement -HandshakeRoot $root -BundleRoot $env:WD_FIXTURE_BUNDLE -ExpectedManifestHash $env:WD_FIXTURE_ANCHOR `
        -FleetDirectory (Join-Path $root 'run n\inner') -LogPath $env:WD_FIXTURE_LOG -ObservedOwner $null -RetireTimeoutMilliseconds 0 -LockTimeoutMilliseconds 0
    throw 'nested directory accepted'
} catch { if ($_.Exception.Message -notlike '*directly under the handshake root*') { throw } }
# The helper refuses to work without the lifecycle helper's functions.
Remove-Item -LiteralPath function:Start-WdWakePublisher
try { $null = Owner; throw 'worked without the lifecycle helper' } catch { if ($_.Exception.Message -notlike '*lifecycle helper*') { throw } }
""")


def test_a_child_that_never_invoked_the_wrapper_does_not_block_later_starts(host, rig):
    invoke(host, rig, r"""
function Start-Failing([string]$Name, $Observed) {
    $script:breakWrapper = 'changed'
    try {
        $r = Start-Run $Name $Observed
        if ($r.State -ceq 'started' -and !(Get-WdWakePublisherOwnedRun $r.Session).Process.WaitForExit(20000)) { throw 'child did not end' }
        return $r
    } finally { Restore-Wrapper }
}
# The launcher that owns the child sees the end and the receipt, and records it.
New-Run 'run a'
$a = Start-Failing 'run a' $null
Expect $a started ''
$closed = Close-WdWakePublisherOwner -HandshakeRoot $root -Session $a.Session -TimeoutMilliseconds 0 -LockTimeoutMilliseconds 20000
[Console]::Out.WriteLine("close after an early end -> $($closed.State) exit=$($closed.ExitCode) recorded=$($closed.Recorded) detail=$($closed.Publisher.Detail)")
if ($closed.State -cne 'exited' -or $closed.ExitCode -ne 1 -or !$closed.Recorded -or (Owner).state -cne 'retired' -or
    $closed.Publisher.Detail -notlike 'the child ended before it invoked the wrapper*') { throw 'early end not recorded' }
New-Run 'run b'
$b = Start-Run 'run b' (Owner) 0
Expect $b started recorded
Ready $b

# A launcher that died after such a start: the next launcher reads the child's receipt itself.
New-Run 'run c'
$launcher = Start-Launcher 'c' @'
$script:breakWrapper = 'changed'
try {
    $r = Start-Run 'run c' (Owner)
    if (!(Get-WdWakePublisherOwnedRun $r.Session).Process.WaitForExit(20000)) { throw 'child did not end' }
} finally { Restore-Wrapper }
Result @{state=$r.State; proof=$r.Proof}
'@
$first = Wait-Launcher $launcher 'c'
if ($first.state -cne 'started' -or $first.proof -cne 'stopped') { throw 'launcher c' }
$owner = Owner
if ($owner.fleet_run_id -cne 'run c' -or $owner.state -cne 'active' -or (State 'run c')) { throw 'an active record without a publisher expected' }
New-Run 'run d'
$d = Start-Run 'run d' $owner 3000
Expect $d started not_invoked
Ready $d
Close-Run $d

# The wrapper was invoked and failed before any publisher record: an exit code proves nothing.
New-Run 'run g'
[IO.File]::WriteAllText((Join-Path $root 'run g\\fixture-fail'), 'x')
$g = Start-Run 'run g' (Owner) 0
Expect $g started recorded
if (!(Get-WdWakePublisherOwnedRun $g.Session).Process.WaitForExit(20000)) { throw 'child did not end' }
$closed = Close-WdWakePublisherOwner -HandshakeRoot $root -Session $g.Session -TimeoutMilliseconds 0 -LockTimeoutMilliseconds 20000
[Console]::Out.WriteLine("close after a failed wrapper -> $($closed.State) exit=$($closed.ExitCode) recorded=$($closed.Recorded)")
if ($closed.State -cne 'exited' -or $closed.ExitCode -ne 1 -or $closed.Recorded -or (Owner).state -cne 'active' -or
    (Test-Path -LiteralPath (Join-Path $root 'run g\\wake-publisher.bootstrap-end.json'))) { throw 'a failed wrapper was taken as over' }
New-Run 'run h'
$h = Start-Run 'run h' (Owner) 400
Expect $h retirement_pending '' 'left no index state record'
if (Started 'run h') { throw 'started over an unresolved run' }

# A launcher that died between process creation and its record: reserved, owner file, and a
# real receipt of a real child that is gone. No launcher recorded which child that was, so the
# receipt has nothing to be matched against and the next publisher is not started.
New-Run 'run e'
Write-WdWakeOwnerRecord $root 'run e' (Get-WdWakePublisherGeneration (Join-Path $root 'run e') 'run e') 'reserved' $null $null
$script:breakWrapper = 'locked'
try {
    $session = Start-WdWakePublisher -BundleRoot $env:WD_FIXTURE_BUNDLE -ExpectedManifestHash $env:WD_FIXTURE_ANCHOR -FleetDirectory (Join-Path $root 'run e') -LogPath $env:WD_FIXTURE_LOG
    $lost = Get-WdWakePublisherOwnedRun $session
    if (!$lost.Process.WaitForExit(20000)) { throw 'child did not end' }
} finally { Restore-Wrapper }
if ($null -eq (Get-WdWakePublisherBootstrapEnd $lost.Directory $lost.RunId $lost.Generation)) { throw 'the reserved run has no receipt' }
New-Run 'run f'
foreach ($attempt in 1, 2) {
    $f = Start-Run 'run f' (Owner) 400
    Expect $f retirement_pending '' 'no recorded child to match'
    if ((Started 'run f') -or (Owner).fleet_run_id -cne 'run e' -or (Owner).state -cne 'reserved') { throw 'an unmatched receipt let a publisher start' }
}
""", left_as_found=("run a", "run c", "run e", "run g"))


def test_a_bootstrap_receipt_is_proof_only_for_its_own_run_and_child(host, rig):
    invoke(host, rig, r"""
# An ended process of the rig gives a child number and start time that name nothing alive.
$ended = Start-Process -FilePath $env:ComSpec -ArgumentList '/c', 'exit' -WindowStyle Hidden -PassThru
$endedTicks = [string]$ended.StartTime.ToUniversalTime().Ticks
$endedId = $ended.Id
$ended.WaitForExit()
$self = [Diagnostics.Process]::GetCurrentProcess()
$number = 0
function Proof([string]$State, [bool]$OwnerFile, $Receipt, [switch]$Index, [switch]$Unfinished, $Child = $endedId, $Ticks = $endedTicks) {
    $script:number++
    $name = "case $script:number"
    New-Run $name
    $directory = Join-Path $root $name
    $generation = Get-WdWakePublisherGeneration $directory $name
    if ($State -ceq 'active') { Write-WdWakeOwnerRecord $root $name $generation 'active' $Child $Ticks }
    else { Write-WdWakeOwnerRecord $root $name $generation 'reserved' $null $null }
    if ($OwnerFile) { [IO.File]::WriteAllBytes((Join-Path $directory 'wake-publisher.owner'), [byte[]]@()) }
    if ($Index) { [void][IO.Directory]::CreateDirectory((Join-Path $directory 'wake-index')) }
    if ($null -ne $Receipt) {
        $record = [ordered]@{schema='wd.wake-publisher-bootstrap-end.v1'; fleet_run_id=$name; generation=$generation; child_pid=$Child
            child_start_ticks=$Ticks; outcome='wrapper_not_invoked'; reason='fixture'}
        $text = (& $Receipt $record) | ConvertTo-Json -Compress
        if ($text -is [string] -and $text.StartsWith('"')) { $text = $text | ConvertFrom-Json }
        $path = Join-Path $directory 'wake-publisher.bootstrap-end.json'
        [IO.File]::WriteAllText($(if ($Unfinished) { $path + '.tmp' } else { $path }), $text)
    }
    return Get-WdWakeRetirementProof $directory (Owner)
}
function Check([string]$Case, $Seen, [string]$Proof, [string]$Detail) {
    [Console]::Out.WriteLine("$Case -> proof=$($Seen.Proof) detail=$($Seen.Detail)")
    if ([string]$Seen.Proof -cne $Proof -or $Seen.Detail -notmatch $Detail) { throw "unexpected proof: $Case" }
}
$same = { param($r) $r }
Check 'active, receipt of the recorded child' (Proof active $true $same) not_invoked ''
Check 'reserved after process creation, receipt of a child that is gone' (Proof reserved $true $same) '' 'no recorded child to match'
Check 'active, receipt names another child number' (Proof active $true { param($r) $r.child_pid = $r.child_pid + 1; $r }) '' 'not of the recorded child'
Check 'active, receipt names another start time' (Proof active $true { param($r) $r.child_start_ticks = [string]([long]$r.child_start_ticks + 10000000); $r }) '' 'not of the recorded child'
Check 'receipt of another run' (Proof active $true { param($r) $r.fleet_run_id = 'case 1'; $r }) '' 'cannot be used'
Check 'receipt of another generation' (Proof reserved $true { param($r) $r.generation = 'f' * 32; $r }) '' 'cannot be used'
Check 'receipt with another outcome' (Proof active $true { param($r) $r.outcome = 'exited'; $r }) '' 'cannot be used'
Check 'receipt with one member more' (Proof reserved $true { param($r) $r.exit_code = 1; $r }) '' 'cannot be used'
Check 'half a receipt' (Proof active $true { param($r) $t = $r | ConvertTo-Json -Compress; $t.Substring(0, [int]($t.Length / 2)) }) '' 'cannot be used'
Check 'receipt still under its first name' (Proof reserved $true $same -Unfinished) '' 'cannot be used'
Check 'receipt beside an index folder, reserved' (Proof reserved $true $same -Index) '' 'contradicts the run directory'
Check 'receipt beside an index folder, active' (Proof active $true $same -Index) '' 'contradicts the run directory'
Check 'receipt without process creation' (Proof reserved $false $same) '' 'contradicts the run directory'
Check 'receipt whose child is alive' (Proof active $true $same -Child $self.Id -Ticks ([string]$self.StartTime.ToUniversalTime().Ticks)) '' 'publisher child is present'
Check 'reserved, receipt whose child is alive' (Proof reserved $true $same -Child $self.Id -Ticks ([string]$self.StartTime.ToUniversalTime().Ticks)) '' 'no recorded child to match'
Check 'no receipt, active, child gone' (Proof active $true $null) '' 'left no index state record'
Check 'no receipt, reserved after process creation' (Proof reserved $true $null) '' 'reserved and its start was not recorded'
Check 'nothing of a launch' (Proof reserved $false $null) never ''

# The same receipt and the same ended child: with the launcher's record of that child it is
# proof, without that record it is not.
$matched = Proof active $true $same
$unmatched = Proof reserved $true $same
if ($matched.Proof -cne 'not_invoked' -or $unmatched.Proof) { throw 'the recorded child identity did not decide' }

# Through the whole start: a receipt of another child keeps the start pending, nothing is started.
$seen = Proof active $true { param($r) $r.child_pid = $r.child_pid + 1; $r }
New-Run 'run n'
$n = Start-Run 'run n' (Owner) 300
Expect $n retirement_pending '' 'not of the recorded child'
if (Started 'run n') { throw 'started over a receipt of another child' }
""")
