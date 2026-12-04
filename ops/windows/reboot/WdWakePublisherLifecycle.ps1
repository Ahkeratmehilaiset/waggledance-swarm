#requires -Version 5.1
# One launcher-owned publisher per private fleet directory. The reservation
# survives launcher and child exit. A new launcher always uses a new run.
if (-not (Get-Variable WdWakePublisherRuns -Scope Script -ErrorAction SilentlyContinue)) {
    $script:WdWakePublisherRuns = @{}
}

function Get-WdWakePublisherPath {
    param([string]$Path, [switch]$Directory)
    if ($Path -notmatch '\A[A-Za-z]:[\\/]') { throw 'Expected an absolute local publisher path' }
    $item = Get-Item -LiteralPath ([IO.Path]::GetFullPath($Path)) -Force -ErrorAction Stop
    if (($Directory -and $item -isnot [IO.DirectoryInfo]) -or
        (!$Directory -and $item -isnot [IO.FileInfo])) { throw 'Unexpected publisher path type' }
    for ($entry = $item; $null -ne $entry; $entry = $parent) {
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point in publisher path' }
        $parent = if ($entry -is [IO.FileInfo]) { $entry.Directory } else { $entry.Parent }
    }
    return $item.FullName
}

function Get-WdWakePublisherHash {
    param([IO.Stream]$Stream)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($Stream)).Replace('-', '') }
    finally { $sha.Dispose() }
}

function Read-WdWakePublisherJson {
    param([string]$Path, [int]$Limit, [string]$ExpectedHash)
    $file = Get-WdWakePublisherPath $Path
    $stream = [IO.File]::Open($file, 'Open', 'Read', ([IO.FileShare]::Read -bor [IO.FileShare]::Delete))
    try {
        $size = $stream.Length
        if ($size -lt 1 -or $size -gt $Limit) { throw 'Invalid publisher record size' }
        $reader = [IO.BinaryReader]::new($stream)
        try { $bytes = $reader.ReadBytes([int]$size) } finally { $reader.Dispose() }
        if ($bytes.Length -ne $size) { throw 'Incomplete publisher record' }
        if ($ExpectedHash) {
            $snapshot = [IO.MemoryStream]::new($bytes)
            try {
                if ((Get-WdWakePublisherHash $snapshot) -ine $ExpectedHash) {
                    throw 'Publisher manifest does not match the external anchor'
                }
            } finally { $snapshot.Dispose() }
        }
        $json = [Text.UTF8Encoding]::new($false, $true).GetString($bytes).TrimStart([char]0xFEFF)
        if (!$json.TrimStart().StartsWith('{')) { throw 'Expected a publisher record object' }
        $record = ConvertFrom-Json -InputObject $json -ErrorAction Stop
        if ($record -isnot [pscustomobject]) { throw 'Expected a publisher record object' }
        return $record
    } finally { $stream.Dispose() }
}

function Get-WdWakePublisherPin {
    param($Manifest, [string]$RelativePath)
    if ($Manifest.files -isnot [pscustomobject]) { throw 'Missing deployment file pins' }
    $pin = $Manifest.files.PSObject.Properties[$RelativePath]
    if ($null -eq $pin -or $pin.Value -isnot [string] -or $pin.Value -notmatch '\A[0-9a-f]{64}\z') {
        throw "Missing publisher deployment pin for $RelativePath"
    }
    return $pin.Value
}

function Open-WdWakePublisherPin {
    param([string]$Path, [string]$Hash)
    $file = Get-WdWakePublisherPath $Path
    $stream = [IO.File]::Open($file, 'Open', 'Read', 'Read')
    try {
        if ((Get-WdWakePublisherHash $stream) -ine $Hash) { throw "Publisher deployment pin mismatch for $file" }
        return $stream
    } catch { $stream.Dispose(); throw }
}

function Get-WdWakePublisherGeneration {
    param([string]$RunDirectory, [string]$RunId)
    $fleet = Read-WdWakePublisherJson (Join-Path $RunDirectory 'wake-fleet.json') 65536
    $generation = Read-WdWakePublisherJson (Join-Path $RunDirectory 'wake-log-generation.json') 4096
    if ($fleet.schema -cne 'wd.wake-fleet.v1' -or $fleet.fleet_run_id -cne $RunId -or
        $generation.generation -isnot [string] -or $generation.generation -cnotmatch '\A[0-9a-f]{32}\z') {
        throw 'Invalid publisher fleet run or log generation'
    }
    return $generation.generation
}

function Invoke-WdWakePublisherStopMarker {
    param($Run, [switch]$Request)
    $lease = Join-Path $Run.Bundle 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
    $guard = Join-Path $Run.Bundle 'tools-bootstrap/tools/wd_wake_guard.ps1'
    $leasePin = Open-WdWakePublisherPin $lease $Run.LeaseHash
    try {
        $guardPin = Open-WdWakePublisherPin $guard $Run.GuardHash
        try {
            . $lease
            if ($Request) {
                if ((Get-WdWakePublisherGeneration $Run.Directory $Run.RunId) -cne $Run.Generation) {
                    throw 'Publisher fleet generation changed before stop'
                }
                Request-WdWakeWaiterStop -Directory $Run.Directory -FleetRunId $Run.RunId
            }
            return Get-WdWakeWaiterStopPath -Directory $Run.Directory -FleetRunId $Run.RunId
        } finally { $guardPin.Dispose() }
    } finally { $leasePin.Dispose() }
}

function Start-WdWakePublisher {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$BundleRoot,
        [Parameter(Mandatory)][ValidatePattern('\A[0-9a-fA-F]{64}\z')][string]$ExpectedManifestHash,
        [Parameter(Mandatory)][string]$FleetDirectory,
        [Parameter(Mandatory)][string]$LogPath
    )
    $bundle = Get-WdWakePublisherPath $BundleRoot -Directory
    $directory = Get-WdWakePublisherPath $FleetDirectory -Directory
    $log = Get-WdWakePublisherPath $LogPath
    $runId = [IO.Path]::GetFileName($directory)
    if (!$runId -or $runId.Length -gt 128 -or
        $log.StartsWith($directory + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Expected an isolated fleet directory and a log outside it'
    }
    $generation = Get-WdWakePublisherGeneration $directory $runId
    $existing = $script:WdWakePublisherRuns[$directory]
    if ($null -ne $existing) {
        # The stored Process object owns the original Windows process handle.
        # A PID on disk is never sufficient to adopt a different launch.
        if ($existing.Bundle -ine $bundle -or $existing.Anchor -ine $ExpectedManifestHash -or
            $existing.Log -ine $log -or $existing.Generation -cne $generation -or
            $existing.Process.HasExited -or (Test-Path -LiteralPath $existing.StopPath)) {
            throw 'Cannot reuse publisher for this fleet run. Supply a fresh run directory.'
        }
        return $existing.Session
    }

    $manifestPath = Join-Path $bundle 'deployment-manifest.json'
    $manifest = Read-WdWakePublisherJson $manifestPath 4194304 $ExpectedManifestHash
    if ($manifest.schema_version -ne 1 -or $manifest.source_commit -cnotmatch '\A[0-9a-f]{40}\z' -or
        $manifest.source_commit -cne [IO.Path]::GetFileName($bundle)) { throw 'Invalid publisher deployment identity' }
    $wrapper = Join-Path $bundle 'Invoke-WdBridgePython.ps1'
    $wrapperHash = Get-WdWakePublisherPin $manifest 'Invoke-WdBridgePython.ps1'
    (Open-WdWakePublisherPin $wrapper $wrapperHash).Dispose()

    $run = @{
        Session = [pscustomobject]@{}
        Bundle = $bundle
        Anchor = $ExpectedManifestHash
        Directory = $directory
        RunId = $runId
        Generation = $generation
        Log = $log
        LeaseHash = Get-WdWakePublisherPin $manifest 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
        GuardHash = Get-WdWakePublisherPin $manifest 'tools-bootstrap/tools/wd_wake_guard.ps1'
        StdoutPath = Join-Path $directory 'wake-publisher.stdout.log'
        StderrPath = Join-Path $directory 'wake-publisher.stderr.log'
    }
    $run.StopPath = Invoke-WdWakePublisherStopMarker $run
    $index = Join-Path $directory 'wake-index'
    foreach ($path in @($run.StopPath, $index, $run.StdoutPath, $run.StderrPath)) {
        if (Test-Path -LiteralPath $path) { throw 'Publisher artifacts already exist. Supply a fresh run directory.' }
    }

    $hostPath = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    if ([IO.Path]::GetFileName($hostPath) -inotmatch '\A(powershell|pwsh)\.exe\z') {
        throw 'Publisher lifecycle requires a Windows PowerShell or pwsh launcher'
    }
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $hostPath
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.WorkingDirectory = $directory
    # Keep paths out of command text. The wrapper receives an argument array
    # under both PowerShell editions, including spaces and apostrophes.
    $bootstrap = {
        $ErrorActionPreference = 'Stop'
        $output = $env:WD_WAKE_PUBLISHER_STDOUT
        $errors = $env:WD_WAKE_PUBLISHER_STDERR
        try {
            $wrapper = $env:WD_WAKE_PUBLISHER_WRAPPER
            $pin = [IO.File]::Open($wrapper, 'Open', 'Read', 'Read')
            try {
                $sha = [Security.Cryptography.SHA256]::Create()
                try { $hash = [BitConverter]::ToString($sha.ComputeHash($pin)).Replace('-', '') }
                finally { $sha.Dispose() }
                if ($hash -ine $env:WD_WAKE_PUBLISHER_WRAPPER_HASH) { throw 'Publisher wrapper changed before child setup' }
                $arguments = @('--run-directory', $env:WD_WAKE_PUBLISHER_RUN, '--log', $env:WD_WAKE_PUBLISHER_LOG, '--follow')
                $global:LASTEXITCODE = 1
                & $wrapper -Tool 'tools/wd_wake_first_publication.py' -VerifyPackage -ToolArguments $arguments > $output 2> $errors
                exit $LASTEXITCODE
            } finally { $pin.Dispose() }
        } catch {
            [IO.File]::AppendAllText($errors, $_.Exception.Message + [Environment]::NewLine)
            exit 1
        }
    }.ToString()
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($bootstrap))
    $info.Arguments = '-NoProfile -NonInteractive -EncodedCommand ' + $encoded
    $childEnv = $info.EnvironmentVariables
    # Rebuild module discovery for the child edition. An outer pwsh can
    # otherwise hand Windows PowerShell incompatible built-in modules.
    $childEnv.Remove('PSModulePath')
    $preservePythonPin = $childEnv['WD_BRIDGE_BUNDLE_ROOT'] -ieq $bundle -and
        $childEnv['WD_REBOOT_EXPECTED_MANIFEST_HASH'] -ieq $ExpectedManifestHash -and
        $childEnv['WD_BRIDGE_PYTHON_SHA256'] -match '\A[0-9a-f]{64}\z'
    foreach ($name in @($childEnv.Keys)) {
        if ($name -like 'AGENT_BRIDGE_*' -or
            ($name -like 'WD_BRIDGE_*' -and (!$preservePythonPin -or $name -notin @('WD_BRIDGE_PYTHON', 'WD_BRIDGE_PYTHON_SHA256')))) {
            $childEnv.Remove($name)
        }
    }
    $childEnv['WD_REBOOT_EXPECTED_MANIFEST_HASH'] = $ExpectedManifestHash
    $childEnv['WD_WAKE_PUBLISHER_WRAPPER'] = $wrapper
    $childEnv['WD_WAKE_PUBLISHER_WRAPPER_HASH'] = $wrapperHash
    $childEnv['WD_WAKE_PUBLISHER_RUN'] = $directory
    $childEnv['WD_WAKE_PUBLISHER_LOG'] = $log
    $childEnv['WD_WAKE_PUBLISHER_STDOUT'] = $run.StdoutPath
    $childEnv['WD_WAKE_PUBLISHER_STDERR'] = $run.StderrPath

    try {
        [IO.File]::Open((Join-Path $directory 'wake-publisher.owner'), 'CreateNew', 'Write', 'Read').Dispose()
    } catch [IO.IOException] {
        throw 'Cannot reserve publisher for this fleet run. Supply a fresh run directory.'
    }
    # Keep the reservation even if the child cannot be started. The caller
    # can diagnose a partial launch without risking a second owner.
    $run.Process = [Diagnostics.Process]::Start($info)
    $script:WdWakePublisherRuns[$directory] = $run
    return $run.Session
}

function Get-WdWakePublisherOwnedRun {
    param($Session)
    foreach ($run in $script:WdWakePublisherRuns.Values) {
        if ([object]::ReferenceEquals($run.Session, $Session)) { return $run }
    }
    throw 'Publisher session is not owned by this launcher'
}

function New-WdWakePublisherResult {
    param($Run, [string]$State, $Boundary, [string]$Detail)
    return [pscustomobject]@{
        State = $State
        ExitCode = if ($Run.Process.HasExited) { $Run.Process.ExitCode } else { $null }
        Boundary = $Boundary
        Detail = $Detail
        StdoutPath = $Run.StdoutPath
        StderrPath = $Run.StderrPath
    }
}

function Get-WdWakePublisherExitResult {
    param($Run)
    if ($Run.Process.ExitCode -eq 0 -and (Test-Path -LiteralPath $Run.StopPath)) {
        return New-WdWakePublisherResult $Run 'stopped'
    }
    return New-WdWakePublisherResult $Run 'exited'
}

function Wait-WdWakePublisherReady {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]$Session,
        [Parameter(Mandatory)][ValidateRange(0,600000)][int]$TimeoutMilliseconds
    )
    $run = Get-WdWakePublisherOwnedRun $Session
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $path = Join-Path $run.Directory 'wake-index/state.json'
    do {
        if ($run.Process.HasExited) { return Get-WdWakePublisherExitResult $run }
        if (Test-Path -LiteralPath $run.StopPath) { return New-WdWakePublisherResult $run 'pending' }
        try {
            if ((Get-WdWakePublisherGeneration $run.Directory $run.RunId) -cne $run.Generation) {
                throw 'Publisher fleet generation changed'
            }
            if (Test-Path -LiteralPath $path) {
                $state = Read-WdWakePublisherJson $path 4096
                if ($state.schema -cne 'wd.wake-index-state.v1' -or $state.fleet_run_id -cne $run.RunId -or
                    $state.generation -cne $run.Generation -or (($state.publisher_pid -isnot [int]) -and ($state.publisher_pid -isnot [long])) -or
                    $state.publisher_pid -le 0 -or $state.state -cnotin @('building','awaiting_append','ready','failed','stopped')) {
                    throw 'Invalid publisher state identity'
                }
                if ($state.state -ceq 'awaiting_append' -and $state.PSObject.Properties['boundary']) {
                    throw 'Incomplete log row cannot carry a published boundary'
                }
                if ($state.state -ceq 'failed') { return New-WdWakePublisherResult $run 'failed' $null $state.error }
                if ($state.state -ceq 'stopped') { return New-WdWakePublisherResult $run 'stopped' }
                if ($state.state -ceq 'ready') {
                    $boundary = $state.boundary
                    if ($boundary.log.generation -cne $run.Generation -or
                        (($boundary.snapshot_id -isnot [int]) -and ($boundary.snapshot_id -isnot [long])) -or
                        $boundary.snapshot_id -le 0 -or
                        $boundary.log.file_identity -isnot [string] -or !$boundary.log.file_identity -or
                        ($boundary.log.offset -isnot [int] -and $boundary.log.offset -isnot [long]) -or
                        $boundary.log.offset -lt 0 -or $boundary.log.prefix_sha256 -cnotmatch '\A[0-9a-f]{64}\z') {
                        throw 'Invalid publisher boundary'
                    }
                    if ($run.Process.HasExited) { return Get-WdWakePublisherExitResult $run }
                    if (Test-Path -LiteralPath $run.StopPath) { return New-WdWakePublisherResult $run 'pending' }
                    return New-WdWakePublisherResult $run 'ready' $boundary
                }
            }
        } catch { return New-WdWakePublisherResult $run 'failed' $null $_.Exception.Message }
        $remaining = $TimeoutMilliseconds - $clock.ElapsedMilliseconds
        if ($remaining -gt 0) { Start-Sleep -Milliseconds ([Math]::Min(50, $remaining)) }
    } while ($clock.ElapsedMilliseconds -lt $TimeoutMilliseconds)
    return New-WdWakePublisherResult $run 'pending'
}

function Stop-WdWakePublisher {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]$Session,
        [Parameter(Mandatory)][ValidateRange(0,600000)][int]$TimeoutMilliseconds
    )
    $run = Get-WdWakePublisherOwnedRun $Session
    $clock = [Diagnostics.Stopwatch]::StartNew()
    if (!$run.Process.HasExited) {
        $null = Invoke-WdWakePublisherStopMarker $run -Request
        $remaining = [int][Math]::Max(0, ($TimeoutMilliseconds - $clock.ElapsedMilliseconds))
        if (!$run.Process.WaitForExit($remaining)) { return New-WdWakePublisherResult $run 'stop_pending' }
    }
    return Get-WdWakePublisherExitResult $run
}
