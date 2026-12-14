#requires -Version 5.1
# One launcher-owned publisher per private fleet directory. The reservation
# survives launcher and child exit. A new launcher always uses a new run.
#
# A child that fails before it invokes the pinned wrapper leaves its own
# word in the run directory, wake-publisher.bootstrap-end.json
# (wd.wake-publisher-bootstrap-end.v1): no publisher was started for this
# run. It names the run, the log generation and the child itself, is written
# whole under another name and then renamed, and is never written once the
# wrapper line was reached. A child that ended any other way leaves nothing,
# and an exit code alone says nothing about a publisher.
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
        ReceiptPath = Join-Path $directory 'wake-publisher.bootstrap-end.json'
    }
    $run.StopPath = Invoke-WdWakePublisherStopMarker $run
    $index = Join-Path $directory 'wake-index'
    # A receipt that is already there was not written by the child of this start.
    foreach ($path in @($run.StopPath, $index, $run.StdoutPath, $run.StderrPath, $run.ReceiptPath, ($run.ReceiptPath + '.tmp'))) {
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
        $invoking = $false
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
                # From here on this child can no longer say that nothing was started.
                $invoking = $true
                & $wrapper -Tool 'tools/wd_wake_first_publication.py' -VerifyPackage -ToolArguments $arguments > $output 2> $errors
                exit $LASTEXITCODE
            } finally { $pin.Dispose() }
        } catch {
            $message = [string]$_.Exception.Message
            if (!$invoking) {
                # The wrapper line was not reached, so this run has no publisher.
                # Written whole and then renamed; a failure here leaves no receipt.
                try {
                    $self = [Diagnostics.Process]::GetCurrentProcess()
                    $record = [ordered]@{
                        schema = 'wd.wake-publisher-bootstrap-end.v1'
                        fleet_run_id = $env:WD_WAKE_PUBLISHER_RUN_ID
                        generation = $env:WD_WAKE_PUBLISHER_GENERATION
                        child_pid = $self.Id
                        child_start_ticks = [string]$self.StartTime.ToUniversalTime().Ticks
                        outcome = 'wrapper_not_invoked'
                        reason = $message.Substring(0, [Math]::Min(300, $message.Length))
                    }
                    $bytes = [Text.UTF8Encoding]::new($false).GetBytes(($record | ConvertTo-Json -Compress))
                    $receipt = $env:WD_WAKE_PUBLISHER_RECEIPT
                    $stream = [IO.FileStream]::new($receipt + '.tmp', 'CreateNew', 'Write', 'None')
                    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
                    [IO.File]::Move($receipt + '.tmp', $receipt)
                } catch { }
            }
            try { [IO.File]::AppendAllText($errors, $message + [Environment]::NewLine) } catch { }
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
    $childEnv['WD_WAKE_PUBLISHER_RUN_ID'] = $runId
    $childEnv['WD_WAKE_PUBLISHER_GENERATION'] = $generation
    $childEnv['WD_WAKE_PUBLISHER_RECEIPT'] = $run.ReceiptPath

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

# The receipt of a child that ended before it invoked the wrapper: the record
# when the run directory holds a whole one for exactly this run and
# generation, nothing when there is none. Throws when one is there and
# cannot be used; a caller then has no evidence.
function Get-WdWakePublisherBootstrapEnd {
    param([string]$Directory, [string]$RunId, [string]$Generation)
    $path = Join-Path $Directory 'wake-publisher.bootstrap-end.json'
    if (![IO.File]::Exists($path)) { return $null }
    $record = Read-WdWakePublisherJson $path 4096
    $fields = @{}
    foreach ($property in $record.PSObject.Properties) { $fields[$property.Name] = $property.Value }
    $names = 'schema', 'fleet_run_id', 'generation', 'child_pid', 'child_start_ticks', 'outcome', 'reason'
    if ($fields.Count -ne $names.Count -or @($names | Where-Object { !$fields.ContainsKey($_) }).Count -gt 0 -or
        $fields.schema -isnot [string] -or $fields.schema -cne 'wd.wake-publisher-bootstrap-end.v1' -or
        $fields.outcome -isnot [string] -or $fields.outcome -cne 'wrapper_not_invoked' -or
        $fields.fleet_run_id -isnot [string] -or $fields.fleet_run_id -cne $RunId -or
        $fields.generation -isnot [string] -or $fields.generation -cne $Generation -or
        ($fields.child_pid -isnot [int] -and $fields.child_pid -isnot [long]) -or
        $fields.child_pid -lt 1 -or $fields.child_pid -gt [int]::MaxValue -or
        $fields.child_start_ticks -isnot [string] -or $fields.child_start_ticks -cnotmatch '\A[1-9][0-9]{17}\z' -or
        $fields.reason -isnot [string]) { throw 'Invalid publisher bootstrap receipt' }
    return $record
}

# That receipt, when it is of the child this launcher started and still owns.
function Get-WdWakePublisherNotInvoked {
    param($Run)
    try {
        if (!$Run.Process.HasExited) { return $null }
        $end = Get-WdWakePublisherBootstrapEnd $Run.Directory $Run.RunId $Run.Generation
        if ($null -ne $end -and $end.child_pid -eq $Run.Process.Id -and
            $end.child_start_ticks -ceq [string]$Run.Process.StartTime.ToUniversalTime().Ticks) { return $end }
    } catch { }
    return $null
}

function New-WdWakePublisherResult {
    param($Run, [string]$State, $Boundary, [string]$Detail, [switch]$CanonicalEligible, [switch]$Rebuilding)
    return [pscustomobject]@{
        State = $State
        ExitCode = if ($Run.Process.HasExited) { $Run.Process.ExitCode } else { $null }
        Boundary = $Boundary
        Detail = $Detail
        CanonicalEligible = [bool]$CanonicalEligible
        Rebuilding = [bool]$Rebuilding
        StdoutPath = $Run.StdoutPath
        StderrPath = $Run.StderrPath
    }
}

function Get-WdWakePublisherExitResult {
    param($Run, [switch]$CanonicalEligible)
    if (Test-Path -LiteralPath $Run.StopPath) {
        if ($Run.Process.ExitCode -eq 0) { return New-WdWakePublisherResult $Run 'stopped' }
        return New-WdWakePublisherResult $Run 'exited'
    }
    # An exit code says nothing about a publisher. The child's own receipt does.
    $end = Get-WdWakePublisherNotInvoked $Run
    if ($null -ne $end) {
        return New-WdWakePublisherResult $Run 'exited' $null ('the child ended before it invoked the wrapper: ' + $end.reason)
    }
    $eligible = $CanonicalEligible -and !(Test-Path -LiteralPath $Run.ReceiptPath)
    return New-WdWakePublisherResult $Run 'exited' -CanonicalEligible:$eligible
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
        # If the child exits during this read, read its final state before classifying the exit.
        $exited = $run.Process.HasExited
        if (Test-Path -LiteralPath $run.StopPath) {
            if ($exited) { return Get-WdWakePublisherExitResult $run }
            return New-WdWakePublisherResult $run 'pending'
        }
        $rebuilding = $false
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
                if (!$exited -and $run.Process.HasExited) { continue }
                if ($state.state -cne 'ready' -and $state.PSObject.Properties['boundary']) {
                    throw 'Unready publisher state cannot carry a published boundary'
                }
                if ($state.state -ceq 'failed') {
                    $kind = $state.PSObject.Properties['failure_kind']
                    $eligible = $null -ne $kind -and $kind.Value -is [string] -and
                        $kind.Value -cin @('unindexable_log', 'index_store_unavailable')
                    if ($exited) { return Get-WdWakePublisherExitResult $run -CanonicalEligible:$eligible }
                    if (Test-Path -LiteralPath $run.StopPath) { return New-WdWakePublisherResult $run 'pending' }
                    return New-WdWakePublisherResult $run 'failed' $null $state.error -CanonicalEligible:$eligible
                }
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
                    if ($exited) { return Get-WdWakePublisherExitResult $run -CanonicalEligible }
                    if (Test-Path -LiteralPath $run.StopPath) { return New-WdWakePublisherResult $run 'pending' }
                    return New-WdWakePublisherResult $run 'ready' $boundary
                }
                $rebuilding = $state.state -cin @('building','awaiting_append')
            }
        } catch { return New-WdWakePublisherResult $run 'failed' $null $_.Exception.Message }
        if ($exited) { return Get-WdWakePublisherExitResult $run -CanonicalEligible:$rebuilding }
        if ($run.Process.HasExited) { continue }
        $remaining = $TimeoutMilliseconds - $clock.ElapsedMilliseconds
        if ($remaining -le 0) {
            if (Test-Path -LiteralPath $run.StopPath) { return New-WdWakePublisherResult $run 'pending' }
            return New-WdWakePublisherResult $run 'pending' $null 'publication_timeout' -CanonicalEligible -Rebuilding:$rebuilding
        }
        Start-Sleep -Milliseconds ([Math]::Min(50, $remaining))
    } while ($true)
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
