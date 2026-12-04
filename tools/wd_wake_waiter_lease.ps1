#requires -Version 5.1
# The launcher supplies a private lane directory. Keep the returned lock open until
# the last lease write. Opening a new session leaves any previous lease intact.
. (Join-Path $PSScriptRoot 'wd_wake_guard.ps1')

function Open-WdWakeWaiterLease {
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][ValidateScript({ $_ -cmatch '\A[a-z][a-z0-9_-]{1,32}\z' })][string]$Agent,
        [Parameter(Mandatory)][ValidateLength(1,128)][string]$FleetRunId,
        [Parameter(Mandatory)][ValidateLength(1,128)][string]$SessionGeneration
    )
    $item = Get-Item -LiteralPath $Directory -ErrorAction Stop
    if ($item -isnot [IO.DirectoryInfo]) { throw 'Expected an existing lane directory' }
    for ($parent = $item; $null -ne $parent; $parent = $parent.Parent) {
        if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point in lane directory' }
    }
    $lockPath = Join-Path $item.FullName 'wake-waiter.lock'
    if ([IO.File]::Exists($lockPath) -and ([IO.File]::GetAttributes($lockPath) -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Reparse point at waiter lock'
    }
    $self = [Diagnostics.Process]::GetCurrentProcess()
    try { $start = $self.StartTime.ToUniversalTime().ToString('o') } finally { $self.Dispose() }
    $lock = New-WdWakeWaiterLock -LockPath $lockPath
    if ($null -eq $lock) { return $null }
    [pscustomobject]@{
        Lock = $lock
        Agent = $Agent
        FleetRunId = $FleetRunId
        SessionGeneration = $SessionGeneration
        ProcessStartUtc = $start
        WaiterStartedUtc = [DateTime]::UtcNow.ToString('o')
    }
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
