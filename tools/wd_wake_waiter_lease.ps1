#requires -Version 5.1
# The launcher supplies a private lane directory. Keep the returned lock open until
# the last lease write. Opening a new session leaves any previous lease intact.
. (Join-Path $PSScriptRoot 'wd_wake_guard.ps1')

function Get-WdWakeDirectory {
    param([Parameter(Mandatory)][string]$Directory)
    $item = Get-Item -LiteralPath $Directory -ErrorAction Stop
    if ($item -isnot [IO.DirectoryInfo]) { throw 'Expected an existing wake directory' }
    for ($parent = $item; $null -ne $parent; $parent = $parent.Parent) {
        if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point in wake directory' }
    }
    return $item.FullName
}

# Publish one log epoch under the launcher's private directory. A conflicting
# epoch requires a new directory. Neither readers nor waiter restarts rotate it.
function Initialize-WdWakeLogGeneration {
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][string]$LogDirectory,
        [Parameter(Mandatory)][ValidateScript({ $_ -cmatch '\A[A-Za-z0-9._:-]{1,128}\z' })][string]$Generation
    )
    $parent = Get-WdWakeDirectory $Directory
    $logParent = Get-WdWakeDirectory $LogDirectory
    if ($parent.TrimEnd('\') -ieq $logParent.TrimEnd('\')) { throw 'Wake generation requires a separate directory' }
    $path = Join-Path $parent 'wake-log-generation.json'
    $bytes = [Text.Encoding]::ASCII.GetBytes(('{"generation":"' + $Generation + '"}'))
    $temp = Join-Path $parent ([IO.Path]::GetRandomFileName())
    $stream = [IO.File]::Open($temp, 'CreateNew', 'Write', 'None')
    try {
        try {
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        try { [IO.File]::Move($temp, $path); return $path }
        catch [IO.IOException] {
            if (($_.Exception.GetBaseException().HResult -band 65535) -notin 80,183) { throw }
        }
        $attributes = [IO.File]::GetAttributes($path)
        if ($attributes -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
            throw 'Expected a plain wake generation file'
        }
        $existing = [IO.File]::Open($path, 'Open', 'Read', 'Read')
        try {
            if ($existing.Length -ne $bytes.Length) { throw 'Wake log generation conflict' }
            foreach ($value in $bytes) {
                if ($existing.ReadByte() -ne $value) { throw 'Wake log generation conflict' }
            }
        } finally { $existing.Dispose() }
        return $path
    } finally { [IO.File]::Delete($temp) }
}

# All lanes use the same private control directory. An empty marker stops exactly
# one fleet run. It is never removed or overwritten when a new run starts.
function Get-WdWakeWaiterStopPath {
    param([string]$Directory, [string]$FleetRunId)
    $parent = Get-WdWakeDirectory $Directory
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $digest = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($FleetRunId)) }
    finally { $sha.Dispose() }
    return [IO.Path]::Combine($parent, ('wake-stop-' + [BitConverter]::ToString($digest).Replace('-', '')))
}

function Request-WdWakeWaiterStop {
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][ValidateLength(1,128)][string]$FleetRunId
    )
    $path = Get-WdWakeWaiterStopPath $Directory $FleetRunId
    try { [IO.File]::Open($path, 'CreateNew', 'Write', 'Read').Dispose() }
    catch [IO.IOException] {
        # Windows reports ERROR_FILE_EXISTS or ERROR_ALREADY_EXISTS on a repeated request.
        if (($_.Exception.GetBaseException().HResult -band 65535) -notin 80,183) { throw }
    }
}

function Test-WdWakeWaiterStop {
    param([Parameter(Mandatory)]$Session)
    if (!$Session.StopPath) { return $false }
    try { [void][IO.File]::GetAttributes($Session.StopPath); return $true }
    catch [IO.FileNotFoundException] { return $false }
}

function Read-WdWakeFleetJson {
    param([string]$Path, [int]$MaxBytes)
    if ([IO.File]::GetAttributes($Path) -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
        throw 'Expected a plain fleet record'
    }
    # Keep the opened snapshot stable while permitting atomic state replacement.
    $stream = [IO.File]::Open($Path, 'Open', 'Read', ([IO.FileShare]::Read -bor [IO.FileShare]::Delete))
    try {
        if ($stream.Length -lt 1 -or $stream.Length -gt $MaxBytes) { throw 'Fleet record size invalid' }
        $reader = [IO.BinaryReader]::new($stream)
        try {
            $bytes = $reader.ReadBytes([int]$stream.Length)
            if ($bytes.Length -ne $stream.Length) { throw 'Incomplete fleet record' }
            return [Text.UTF8Encoding]::new($false, $true).GetString($bytes) | ConvertFrom-Json -ErrorAction Stop
        } finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
}

function Open-WdWakeWaiterLease {
    [CmdletBinding(DefaultParameterSetName='Independent')]
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][ValidateScript({ $_ -cmatch '\A[a-z][a-z0-9_-]{1,32}\z' })][string]$Agent,
        [Parameter(Mandatory)][ValidateLength(1,128)][string]$FleetRunId,
        [Parameter(Mandatory)][ValidateLength(1,128)][string]$SessionGeneration,
        [Parameter(ParameterSetName='Independent')][string]$StopDirectory,
        [Parameter(ParameterSetName='Fleet',Mandatory)][string]$FleetDirectory
    )
    $laneDirectory = Get-WdWakeDirectory $Directory
    $generationPath = $null
    $generation = $null
    if ($PSCmdlet.ParameterSetName -eq 'Fleet') {
        $StopDirectory = Get-WdWakeDirectory $FleetDirectory
        $fleet = Read-WdWakeFleetJson (Join-Path $StopDirectory 'wake-fleet.json') 65536
        if ($fleet -isnot [pscustomobject] -or $fleet.schema -isnot [string] -or
            $fleet.schema -cne 'wd.wake-fleet.v1' -or $fleet.fleet_run_id -isnot [string] -or
            $fleet.fleet_run_id -cne $FleetRunId -or [IO.Path]::GetFileName($StopDirectory) -cne $FleetRunId -or
            $fleet.lanes -isnot [array] -or $fleet.lanes.Count -gt 32) {
            throw 'Unexpected fleet record'
        }
        $mine = @($fleet.lanes | Where-Object { $_.agent -is [string] -and $_.agent -ceq $Agent })
        if ($mine.Count -ne 1 -or $mine[0].folder -isnot [string] -or
            ![string]::Equals($mine[0].folder, $laneDirectory, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Waiter lane directory does not match the fleet record'
        }
        $generationPath = Join-Path $StopDirectory 'wake-log-generation.json'
        $generation = (Read-WdWakeFleetJson $generationPath 4096).generation
        if ($generation -isnot [string] -or $generation -cnotmatch '\A[0-9a-f]{32}\z') {
            throw 'Invalid fleet log generation'
        }
    }
    $lockPath = Join-Path $laneDirectory 'wake-waiter.lock'
    $stopPath = if ($StopDirectory) { Get-WdWakeWaiterStopPath $StopDirectory $FleetRunId }
    if ([IO.File]::Exists($lockPath) -and ([IO.File]::GetAttributes($lockPath) -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Reparse point at waiter lock'
    }
    $self = [Diagnostics.Process]::GetCurrentProcess()
    try { $start = $self.StartTime.ToUniversalTime().ToString('o') } finally { $self.Dispose() }
    $lock = New-WdWakeWaiterLock -LockPath $lockPath
    if ($null -eq $lock) { return $null }
    $session = [pscustomobject]@{
        Lock = $lock
        StopPath = $stopPath
        GenerationPath = $generationPath
        LogGeneration = $generation
        Agent = $Agent
        FleetRunId = $FleetRunId
        SessionGeneration = $SessionGeneration
        ProcessStartUtc = $start
        WaiterStartedUtc = [DateTime]::UtcNow.ToString('o')
    }
    try {
        if (Test-WdWakeWaiterStop $session) { throw [OperationCanceledException]::new('Fleet stop requested') }
        return $session
    } catch { $lock.Dispose(); throw }
}

# Return the reader's original JSON so PowerShell never rewrites dates or revision
# types in the evidence. A valid unknown-coverage response also passes through.
function Read-WdWakeWaiterRequest {
    [CmdletBinding(DefaultParameterSetName='FleetPublication')]
    param(
        [Parameter(Mandatory)]$Session,
        [Parameter(ParameterSetName='Pinned',Mandatory)]$Boundary,
        [Parameter(ParameterSetName='Pinned',Mandatory)][string]$IndexPath,
        [Parameter(Mandatory)][string]$LogPath,
        [Parameter(Mandatory)][string]$RequestId,
        [Parameter(Mandatory)][AllowNull()][AllowEmptyString()]$Revision
    )
    $ErrorActionPreference = 'Stop'
    if ($Session.Lock -isnot [IO.FileStream] -or !$Session.Lock.CanWrite -or !$Session.GenerationPath) {
        throw 'Indexed read requires an open fleet waiter'
    }
    if ($PSCmdlet.ParameterSetName -eq 'FleetPublication') {
        $directory = Get-WdWakeDirectory (Join-Path (Split-Path -Parent $Session.GenerationPath) 'wake-index')
        $state = Read-WdWakeFleetJson (Join-Path $directory 'state.json') 4096
        if ($state -isnot [pscustomobject] -or $state.schema -isnot [string] -or
            $state.state -isnot [string] -or $state.fleet_run_id -isnot [string] -or
            $state.generation -isnot [string] -or $state.boundary -isnot [pscustomobject] -or
            $state.schema -cne 'wd.wake-index-state.v1' -or $state.state -cne 'ready' -or
            $state.fleet_run_id -cne $Session.FleetRunId -or $state.generation -cne $Session.LogGeneration) {
            throw 'No ready wake index for this fleet run'
        }
        $Boundary = $state.boundary
        $IndexPath = Join-Path $directory 'index.sqlite'
    }
    if ($Boundary.log.generation -isnot [string] -or
        ![string]::Equals($Boundary.log.generation, $Session.LogGeneration, [StringComparison]::Ordinal)) {
        throw 'Waiter log generation mismatch'
    }
    if (Test-WdWakeWaiterStop $Session) { throw [OperationCanceledException]::new('Fleet stop requested') }
    if (!$env:WD_BRIDGE_PYTHON_WRAPPER -or $env:WD_REBOOT_EXPECTED_MANIFEST_HASH -notmatch '^[a-f0-9]{64}$') {
        throw 'Missing launcher wrapper or manifest anchor'
    }
    $json = ConvertTo-Json -InputObject @{boundary=$Boundary; revision=$Revision} -Compress -Depth 12
    $token = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
    $arguments = @('--index', $IndexPath, '--log', $LogPath, '--wake-generation-path', $Session.GenerationPath,
        '--lookup-json-base64', $token, '--request-id', $RequestId, '--responder', $Session.Agent)
    $lines = @(& $env:WD_BRIDGE_PYTHON_WRAPPER tools/wd_wake_dispatch_read.py @arguments)
    $code = $LASTEXITCODE
    if (Test-WdWakeWaiterStop $Session) { throw [OperationCanceledException]::new('Fleet stop requested') }
    if ($code -notin 0,1 -or $lines.Count -ne 1 -or $lines[0] -isnot [string]) {
        throw "Unexpected indexed reader output (exit $code)"
    }
    $reply = ConvertFrom-Json -InputObject $lines[0]
    if ($reply.schema -cne 'wd.wake-dispatch-read.v1' -or $reply.authority_effect -cne 'none' -or
        ($code -eq 1 -and ($reply.coverage -cne 'unknown' -or $null -ne $reply.result -or !$reply.reason)) -or
        ($code -eq 0 -and ($reply.coverage -cne 'known' -or $null -eq $reply.result -or
            $reply.query.request_id -cne $RequestId -or $reply.query.responder -cne $Session.Agent))) {
        throw 'Unexpected indexed reader response'
    }
    return $lines[0]
}

function Write-WdWakeWaiterLease {
    param(
        [Parameter(Mandatory)]$Session,
        [Parameter(Mandatory)][ValidateSet('waiting','printing','quota_wait','ended')][string]$State,
        [Parameter(Mandatory)][AllowNull()][System.Collections.IDictionary]$Cursor,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$PrintedIds,
        [Nullable[DateTimeOffset]]$QuotaHoldUntilUtc,
        [Nullable[DateTimeOffset]]$LastTurnErrorUtc,
        [string]$LastTurnErrorReason
    )
    $lock = $Session.Lock
    if ($lock -isnot [IO.FileStream] -or !$lock.CanWrite) { throw 'Waiter lock is not open' }
    if ($State -ne 'ended' -and (Test-WdWakeWaiterStop $Session)) {
        throw [OperationCanceledException]::new('Fleet stop requested')
    }
    if ($State -eq 'quota_wait' -and $null -eq $QuotaHoldUntilUtc) { throw 'Quota wait needs a reset time' }
    $quota = $null
    $failure = $null
    if ($null -ne $QuotaHoldUntilUtc) { $quota = $QuotaHoldUntilUtc.UtcDateTime.ToString('o') }
    if ($LastTurnErrorReason -and $null -eq $LastTurnErrorUtc) { throw 'Turn error needs an observation time' }
    if ($null -ne $LastTurnErrorUtc) {
        $failure = @{utc=$LastTurnErrorUtc.UtcDateTime.ToString('o'); reason=$LastTurnErrorReason}
    }
    $record = [ordered]@{
        schema = 'wd.wake-waiter-lease.v1'
        agent = $Session.Agent
        pid = $PID
        process_start_utc = $Session.ProcessStartUtc
        fleet_run_id = $Session.FleetRunId
        session_generation = $Session.SessionGeneration
        waiter_started_utc = $Session.WaiterStartedUtc
        state = $State.ToLowerInvariant()
        cursor = $Cursor
        printed_ids = $PrintedIds
        quota_hold_until_utc = $quota
        last_turn_error = $failure
    }
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes(($record | ConvertTo-Json -Compress -Depth 20 -ErrorAction Stop))
    if ($bytes.Length -gt 65536) { throw 'Waiter lease exceeds the guard read limit' }
    $directory = [IO.Path]::GetDirectoryName($lock.Name)
    $path = Join-Path $directory 'wake-waiter-lease.json'
    $temp = Join-Path $directory ([IO.Path]::GetRandomFileName())
    $stream = [IO.File]::Open($temp, 'CreateNew', 'Write', 'None')
    try {
        try {
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        if ([IO.File]::Exists($path)) {
            if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point at waiter lease' }
            [IO.File]::Replace($temp, $path, [System.Management.Automation.Language.NullString]::Value)
        } else {
            [IO.File]::Move($temp, $path)
        }
    } finally { [IO.File]::Delete($temp) }
}
