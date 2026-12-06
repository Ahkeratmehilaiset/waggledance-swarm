# SPDX-License-Identifier: Apache-2.0
<#
Wake guard for the operator's monitor window: one row that says, per lane, whether the
lane can be woken right now. Step 4 of the "heratysvahti" plan (final v4, 2026-12-03).

This file is a library. Its one caller is the monitor window, and only when that window is
started with -WakeFleetPath (see docs/operations/WAKE_GUARD.md). It runs no model,
makes no network call, writes no bridge event and never opens or closes a window. It reads
two small files per lane that the lane's own waiter writes, and it takes the lane's open
work as an input from the shared wake state machine. It keeps no second rule for what
counts as open work.

The interface it reads (waiter side, reference helper New-WdWakeWaiterLock below):

  wake-waiter.lock        A persistent file of 31 bytes. The waiter opens it with read and
                          write sharing (no delete sharing), takes a byte range lock on
                          byte 0, makes sure byte 0 is there, writes its owner record into
                          bytes 1 to 30 (pid as 10 digits, a blank, process start time as
                          19 digits of UTC ticks) and keeps the lock for its whole life.
                          Nobody truncates, replaces or deletes a live lock. The system
                          frees the lock when the process dies.
  wake-waiter-lease.json  UTF-8 without a mark, replaced atomically, schema
                          wd.wake-waiter-lease.v1: agent, pid, process_start_utc,
                          fleet_run_id, waiter_started_utc, state (waiting | printing |
                          quota_wait | ended), quota_hold_until_utc, last_turn_error
                          (null or {utc, reason}); cursor and printed are opaque here.

Both live in one folder per lane that the caller passes in (for the pilot: .codex-audit in
the lane's worktree). The fleet run id, the boot start time and the list of expected lanes
are passed in by the caller from the coordinating launcher; the guard never guesses them.

The guard probes the lock by opening the existing file read-only with read and write
sharing and reading byte 0. It never takes a lock and never opens the file exclusively, so
it cannot make a starting waiter fail. A lock violation means a live holder; one byte read
means free at that moment; a missing folder, an empty file, access denied and every other
error mean "cannot tell". The probe cannot see who has the lock, so a held lock counts as
this boot's waiter only together with a lease of the same lane and fleet run that names the
process in the lock's owner record (same pid, same start time). Anything inconsistent is reported as "cannot tell" and sampled
again on the next pass, never as "no waiter" and never as "listening".

A waiter ends when it wakes its lane. A lane may start its next waiter first thing in the
turn (plan v4) or only when the turn ends; both read correctly here. With a lock the lane
is listening or working; without one, a running turn is working and only a lane with no
lock and no running turn is reported as having no waiter.

Works on Windows PowerShell 5.1 and PowerShell 7.
#>

$script:WdWakeGuardLeaseSchema = 'wd.wake-waiter-lease.v1'
$script:WdWakeGuardLeaseStates = @('waiting', 'printing', 'quota_wait', 'ended')

function Get-WdWakeGuardBaseError {
    # A .NET call from PowerShell arrives wrapped; return the innermost useful exception.
    param($ErrorRecord)
    $e = $ErrorRecord.Exception
    while ($null -ne $e.InnerException -and
        -not ($e -is [IO.IOException]) -and -not ($e -is [UnauthorizedAccessException])) {
        $e = $e.InnerException
    }
    return $e
}

function Get-WdWakeGuardField {
    # One field of an input object or table; $null when it is not there. Safe under strict mode.
    param($Object, [string]$Name)
    if ($null -eq $Object) { return $null }
    if ($Object -is [Collections.IDictionary]) {
        if ($Object.Contains($Name)) { return $Object[$Name] }
        return $null
    }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) { return $null }
    return $property.Value
}

function ConvertTo-WdWakeGuardUtc {
    # Lease times arrive as text on 5.1 and as DateTime on 7. Anything else is no time.
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [DateTime]) {
        if ($Value.Kind -eq [DateTimeKind]::Unspecified) { return [DateTime]::SpecifyKind($Value, [DateTimeKind]::Utc) }
        return $Value.ToUniversalTime()
    }
    if ($Value -is [DateTimeOffset]) { return $Value.UtcDateTime }
    if ($Value -isnot [string] -or $Value.Length -gt 64) { return $null }
    $parsed = [DateTimeOffset]::MinValue
    $style = [Globalization.DateTimeStyles]::AssumeUniversal
    if ([DateTimeOffset]::TryParse($Value, [Globalization.CultureInfo]::InvariantCulture, $style, [ref]$parsed)) {
        return $parsed.UtcDateTime
    }
    return $null
}

function ConvertTo-WdWakeGuardCell {
    # Text from a lease is outside text. Render it as printable ASCII with a length cap.
    param($Text, [int]$MaxLength = 60)
    if ($null -eq $Text) { return '' }
    # White space of any kind first becomes one blank; then whatever is not printable ASCII shows as '?'.
    $clean = (([string]$Text) -replace '\s+', ' ').Trim()
    $clean = $clean -replace '[^\x20-\x7E]', '?'
    if ($clean.Length -gt $MaxLength) { $clean = $clean.Substring(0, [Math]::Max(0, $MaxLength - 3)) + '...' }
    return $clean
}

function New-WdWakeWaiterLock {
    <#
    Reference for the waiter side: take the lane's waiter lock or give up after the wait,
    and write the owner record. Returns the open stream (keep it for the life of the waiter)
    or $null when another waiter has the lock. The lease the waiter writes next must carry
    the same pid and process start time.
    #>
    param([Parameter(Mandatory)][string]$LockPath, [ValidateRange(0, 60000)][int]$WaitMilliseconds = 2000)
    $stream = New-Object IO.FileStream($LockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite, 1)
    $taken = $false
    $ready = $false
    try {
        $deadline = [DateTime]::UtcNow.AddMilliseconds($WaitMilliseconds)
        while ($true) {
            try { $stream.Lock(0, 1); $taken = $true; break }
            catch {
                if ([DateTime]::UtcNow -ge $deadline) { break }
                Start-Sleep -Milliseconds 50
            }
        }
        if ($taken) {
            # Only the lock owner writes: first the one byte the probe reads, then the owner record in
            # bytes 1 to 30 (its pid and its process start time in UTC ticks). Never truncate.
            if ($stream.Length -lt 1) { $stream.WriteByte(87) }
            $self = [Diagnostics.Process]::GetCurrentProcess()
            try { $record = '{0:D10} {1:D19}' -f $self.Id, $self.StartTime.ToUniversalTime().Ticks }
            finally { $self.Dispose() }
            $bytes = [Text.Encoding]::ASCII.GetBytes($record)
            $stream.Position = 1
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush()
            $ready = $true
        }
    } finally {
        # Also after an error behind the lock (a full disk, a start time that cannot be read): closing the
        # stream gives the byte lock back, so a waiter that tries again does not meet its own lock.
        if (-not $ready) { $stream.Dispose() }
    }
    if ($ready) { return $stream }
    return $null
}

function Test-WdWakeWaiterLock {
    <#
    held    a live process has the byte lock (Win32 error 33 on reading byte 0)
    free    one byte was read, so nobody had the lock at that moment
    absent  the folder is there and holds no lock file
    unknown the guard cannot tell: no such folder, an empty file, access denied, any other error
    #>
    param([Parameter(Mandatory)][string]$LockPath)
    $share = [IO.FileShare]::ReadWrite
    $stream = $null
    try {
        try {
            $stream = New-Object IO.FileStream($LockPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share, 1)
        } catch {
            $e = Get-WdWakeGuardBaseError $_
            # No file in a folder that is there is a fact. A folder that is not there is a wrong path or a
            # roster problem, and says nothing about the lane.
            if ($e -is [IO.FileNotFoundException]) { return 'absent' }
            return 'unknown'
        }
        try {
            $buffer = New-Object byte[] 1
            if ($stream.Read($buffer, 0, 1) -eq 1) { return 'free' }
            return 'unknown'
        } catch {
            $e = Get-WdWakeGuardBaseError $_
            if ($e -is [IO.IOException] -and (($e.HResult -band 0xFFFF) -eq 33)) { return 'held' }
            return 'unknown'
        }
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
    }
}

function Read-WdWakeWaiterLockOwner {
    <#
    The owner record of the lock file: bytes 1 to 30, written by a waiter right after it took the
    byte lock and by nobody else. It names the process that took the lock last, which is the
    process that has it now when the lock is taken. Returns status ok | none | unreadable, with
    pid and process_start_utc. Reads beside the locked byte; takes no lock.
    #>
    param([Parameter(Mandatory)][string]$LockPath)
    $none = [pscustomobject]@{ status = 'none'; pid = 0; process_start_utc = $null }
    $unreadable = [pscustomobject]@{ status = 'unreadable'; pid = 0; process_start_utc = $null }
    $stream = $null
    try {
        $stream = New-Object IO.FileStream($LockPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite, 1)
        if ($stream.Length -lt 31) { return $none }
        $stream.Position = 1
        $buffer = New-Object byte[] 30
        $read = 0
        while ($read -lt 30) {
            $step = $stream.Read($buffer, $read, 30 - $read)
            if ($step -le 0) { break }
            $read += $step
        }
        if ($read -ne 30) { return $unreadable }
        $text = [Text.Encoding]::ASCII.GetString($buffer)
        if ($text -cnotmatch '\A([0-9]{10}) ([0-9]{19})\z') { return $unreadable }
        $ownerPid = [long]$Matches[1]
        $ticks = [long]$Matches[2]
        if ($ownerPid -le 0 -or $ownerPid -gt [int]::MaxValue -or $ticks -gt [DateTime]::MaxValue.Ticks) { return $unreadable }
        return [pscustomobject]@{ status = 'ok'; pid = [int]$ownerPid; process_start_utc = (New-Object DateTime($ticks, [DateTimeKind]::Utc)) }
    } catch {
        return $unreadable
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
    }
}

function Test-WdWakeLockOwnerIsLease {
    <#
    match | mismatch | unknown: is the process in the lock's owner record the one the lease names?
    The byte probe alone cannot see who has the lock; this is the link between the two files.
    #>
    param([Parameter(Mandatory)]$Owner, [Parameter(Mandatory)]$Lease, [ValidateRange(0, 60)][int]$ToleranceSeconds = 2)
    if ($null -eq $Owner -or $Owner.status -cne 'ok' -or $null -eq $Lease) { return 'unknown' }
    if ($Owner.pid -ne $Lease.pid) { return 'mismatch' }
    if ([Math]::Abs(($Owner.process_start_utc - $Lease.process_start_utc).TotalSeconds) -gt $ToleranceSeconds) { return 'mismatch' }
    return 'match'
}

function Read-WdWakeWaiterLease {
    <#
    Returns status ok | absent | unreadable, with the checked lease or the reason.
    A lease that fails any check is unreadable as a whole; no field of it is used.
    #>
    param([Parameter(Mandatory)][string]$LeasePath, [string]$Agent = '', [ValidateRange(256, 1048576)][int]$MaxBytes = 65536)
    $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
    $bytes = $null
    $stream = $null
    try {
        try {
            $stream = New-Object IO.FileStream($LeasePath, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share, 4096)
        } catch {
            $e = Get-WdWakeGuardBaseError $_
            if ($e -is [IO.FileNotFoundException] -or $e -is [IO.DirectoryNotFoundException]) {
                return [pscustomobject]@{ status = 'absent'; reason = 'no lease file'; lease = $null }
            }
            return [pscustomobject]@{ status = 'unreadable'; reason = 'cannot open the lease file'; lease = $null }
        }
        if ($stream.Length -gt $MaxBytes) {
            return [pscustomobject]@{ status = 'unreadable'; reason = 'lease file is too large'; lease = $null }
        }
        $bytes = New-Object byte[] ([int]$stream.Length)
        $read = 0
        while ($read -lt $bytes.Length) {
            $step = $stream.Read($bytes, $read, $bytes.Length - $read)
            if ($step -le 0) { break }
            $read += $step
        }
        if ($read -ne $bytes.Length) {
            return [pscustomobject]@{ status = 'unreadable'; reason = 'lease file changed while it was read'; lease = $null }
        }
    } catch {
        return [pscustomobject]@{ status = 'unreadable'; reason = 'cannot read the lease file'; lease = $null }
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
    }
    $start = 0
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) { $start = 3 }
    $raw = $null
    try {
        $text = (New-Object Text.UTF8Encoding($false, $true)).GetString($bytes, $start, $bytes.Length - $start)
        # PowerShell 7 unrolls a one-element list, so the shape is checked on the text itself.
        if (-not $text.TrimStart().StartsWith('{')) {
            return [pscustomobject]@{ status = 'unreadable'; reason = 'lease file is not one JSON object'; lease = $null }
        }
        $raw = $text | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return [pscustomobject]@{ status = 'unreadable'; reason = 'lease file is not valid JSON'; lease = $null }
    }
    if ($null -eq $raw -or $raw -is [array] -or $raw -isnot [pscustomobject]) {
        return [pscustomobject]@{ status = 'unreadable'; reason = 'lease file is not one JSON object'; lease = $null }
    }
    $field = { param($name) $p = $raw.PSObject.Properties[$name]; if ($null -eq $p) { $null } else { $p.Value } }
    $bad = { param($why) [pscustomobject]@{ status = 'unreadable'; reason = $why; lease = $null } }
    if ((& $field 'schema') -isnot [string] -or (& $field 'schema') -cne $script:WdWakeGuardLeaseSchema) { return & $bad 'lease schema is not wd.wake-waiter-lease.v1' }
    $leaseAgent = & $field 'agent'
    if ($leaseAgent -isnot [string] -or $leaseAgent -cnotmatch '\A[a-z][a-z0-9_-]{1,32}\z') { return & $bad 'lease agent name is not valid' }
    if ($Agent -and $leaseAgent -cne $Agent) { return & $bad 'lease belongs to another lane' }
    $leasePid = & $field 'pid'
    if (($leasePid -isnot [int] -and $leasePid -isnot [long]) -or $leasePid -le 0 -or $leasePid -gt [int]::MaxValue) { return & $bad 'lease pid is not valid' }
    $processStart = ConvertTo-WdWakeGuardUtc (& $field 'process_start_utc')
    if ($null -eq $processStart) { return & $bad 'lease process start time is not valid' }
    $waiterStart = ConvertTo-WdWakeGuardUtc (& $field 'waiter_started_utc')
    if ($null -eq $waiterStart) { return & $bad 'lease waiter start time is not valid' }
    $fleetStartId = & $field 'fleet_run_id'
    if ($fleetStartId -isnot [string] -or $fleetStartId.Length -lt 1 -or $fleetStartId.Length -gt 128) { return & $bad 'lease fleet run id is not valid' }
    $state = & $field 'state'
    if ($state -isnot [string] -or $script:WdWakeGuardLeaseStates -cnotcontains $state) { return & $bad 'lease state is not known' }
    $quotaRaw = & $field 'quota_hold_until_utc'
    $quotaUntil = ConvertTo-WdWakeGuardUtc $quotaRaw
    if ($null -ne $quotaRaw -and $null -eq $quotaUntil) { return & $bad 'lease quota wait time is not valid' }
    $errorUtc = $null
    $errorReason = ''
    $errorRaw = & $field 'last_turn_error'
    if ($null -ne $errorRaw) {
        if ($errorRaw -isnot [pscustomobject]) { return & $bad 'lease turn error is not valid' }
        $errorUtc = ConvertTo-WdWakeGuardUtc (Get-WdWakeGuardField $errorRaw 'utc')
        if ($null -eq $errorUtc) { return & $bad 'lease turn error time is not valid' }
        $reasonProperty = $errorRaw.PSObject.Properties['reason']
        if ($null -ne $reasonProperty) { $errorReason = [string]$reasonProperty.Value }
    }
    return [pscustomobject]@{
        status = 'ok'; reason = ''
        lease = [pscustomobject]@{
            agent = $leaseAgent; pid = [int]$leasePid; process_start_utc = $processStart
            fleet_run_id = $fleetStartId; waiter_started_utc = $waiterStart; state = $state
            quota_hold_until_utc = $quotaUntil; last_turn_error_utc = $errorUtc; last_turn_error_reason = $errorReason
        }
    }
}

function Format-WdWakeGuardClock {
    # The operator's locale must not change the row: always HH:mm with a colon, in UTC.
    # A time more than 20 hours from now carries its date, so a reset next week does not read as today.
    param([DateTime]$Utc, $NowUtc = $null)
    $format = 'HH:mm'
    if ($null -ne $NowUtc -and [Math]::Abs(($Utc - $NowUtc).TotalHours) -ge 20) { $format = 'MM-dd HH:mm' }
    return $Utc.ToString($format, [Globalization.CultureInfo]::InvariantCulture) + 'Z'
}

function Format-WdWakeGuardAge {
    param([double]$Seconds)
    if ($Seconds -lt 0) { $Seconds = 0 }
    if ($Seconds -lt 90) { return ('{0} s' -f [int][Math]::Floor($Seconds)) }
    if ($Seconds -lt 5400) { return ('{0} min' -f [int][Math]::Floor($Seconds / 60)) }
    return ('{0} h' -f [int][Math]::Floor($Seconds / 3600))
}

function Get-WdWakeGuardState {
    <#
    The decision, with no file or process access: the same inputs always give the same row.

    Lock            held | free | absent | unknown, from Test-WdWakeWaiterLock.
    LeaseResult     from Read-WdWakeWaiterLease.
    FleetRunId, BootStartedUtc  from the coordinating launcher; without them the row is
                    "cannot tell", because no lease can be tied to this boot.
    Work            the lane's outstanding work and turn records from the shared wake state
                    machine and telemetry, or $null when they are not known: open_count,
                    oldest_open_utc, turn_begun_utc, turn_completed_utc (the lane's latest),
                    turn_records_complete ($true only when the producer vouches that a
                    missing turn time means no turn; anything else keeps the open count
                    but turns a missing waiter or a missing turn into a warning).
    WaiterMissingSinceUtc  when the caller first saw this lane without a held lock.
    LockOwner       match | mismatch | unknown, from Test-WdWakeLockOwnerIsLease: whether the
                    lock's owner record names the process of the lease. Used only beside a
                    taken lock.
    HeldWithStaleLeaseSinceUtc  when the caller first saw a held lock beside a lease that is not
                    shown to be the owner's: it says "ended", the owner record names another
                    process, or there is no readable owner record.
    #>
    param(
        [Parameter(Mandatory)][string]$Agent,
        [Parameter(Mandatory)][DateTime]$NowUtc,
        [string]$FleetRunId = '',
        $BootStartedUtc = $null,
        [Parameter(Mandatory)][ValidateSet('held', 'free', 'absent', 'unknown')][string]$Lock,
        [Parameter(Mandatory)]$LeaseResult,
        $Work = $null,
        $WaiterMissingSinceUtc = $null,
        [ValidateSet('match', 'mismatch', 'unknown')][string]$LockOwner = 'unknown',
        $HeldWithStaleLeaseSinceUtc = $null,
        [switch]$ClosedOnPurpose,
        [ValidateRange(30, 3600)][int]$BootGraceSeconds = 300,
        [ValidateRange(10, 3600)][int]$MissingWaiterSeconds = 120,
        [ValidateRange(30, 3600)][int]$OpenWorkSeconds = 300,
        [ValidateRange(60, 86400)][int]$AnswerSeconds = 900,
        [ValidateRange(60, 86400)][int]$TurnTrustSeconds = 3600,
        [ValidateRange(60, 604800)][int]$RequestAgeSeconds = 2700,
        [ValidateRange(1, 3600)][int]$EndedLeaseGraceSeconds = 30
    )
    # A caller that passes local time must not shift every age by its time zone.
    $NowUtc = ConvertTo-WdWakeGuardUtc $NowUtc
    $row = { param($state, $grade, $text)
        [pscustomobject]@{ agent = $Agent; state = $state; grade = $grade; text = (ConvertTo-WdWakeGuardCell $text 110) } }

    $lease = $null
    if ($null -ne $LeaseResult -and $LeaseResult.status -ceq 'ok' -and $LeaseResult.lease.fleet_run_id -ceq $FleetRunId) {
        $lease = $LeaseResult.lease
    }
    $openCount = 0
    $oldestOpen = $null
    $turnBegun = $null
    $turnCompleted = $null
    $workKnown = $null -ne $Work
    $turnsKnown = $false
    if ($workKnown) {
        $rawCount = Get-WdWakeGuardField $Work 'open_count'
        if (($rawCount -is [int] -or $rawCount -is [long]) -and $rawCount -ge 0 -and $rawCount -le 100000) { $openCount = [int]$rawCount }
        else { $workKnown = $false }
        $oldestOpen = ConvertTo-WdWakeGuardUtc (Get-WdWakeGuardField $Work 'oldest_open_utc')
        $turnBegun = ConvertTo-WdWakeGuardUtc (Get-WdWakeGuardField $Work 'turn_begun_utc')
        $turnCompleted = ConvertTo-WdWakeGuardUtc (Get-WdWakeGuardField $Work 'turn_completed_utc')
        if ($openCount -gt 0 -and $null -eq $oldestOpen) { $workKnown = $false }
        if (-not $workKnown) { $openCount = 0; $oldestOpen = $null; $turnBegun = $null; $turnCompleted = $null }
        # A missing turn time means "no turn" only when the producer says its turn records are complete.
        # Without that word a given time is still used, but the lack of one proves nothing.
        else { $turnsKnown = (Get-WdWakeGuardField $Work 'turn_records_complete') -is [bool] -and (Get-WdWakeGuardField $Work 'turn_records_complete') }
    }
    $waiting = ''
    if (-not $workKnown) { $waiting = ', open work not known' }
    else {
        if ($openCount -gt 0) {
            $waiting = ', {0} waiting, oldest {1}' -f $openCount, (Format-WdWakeGuardAge ($NowUtc - $oldestOpen).TotalSeconds)
        }
        if (-not $turnsKnown) { $waiting += ', turn records not complete' }
    }

    if ($ClosedOnPurpose) { return & $row 'closed_on_purpose' 'info' ('closed on purpose' + $waiting) }

    $bootStarted = ConvertTo-WdWakeGuardUtc $BootStartedUtc
    if (-not $FleetRunId -or $null -eq $bootStarted) {
        return & $row 'cannot_tell' 'warn' ('cannot tell, fleet run or boot time not given' + $waiting)
    }
    if ($Lock -ceq 'unknown') {
        return & $row 'cannot_tell' 'warn' ('cannot tell if a waiter runs' + $waiting)
    }
    if ($null -ne $LeaseResult -and $LeaseResult.status -ceq 'unreadable') {
        return & $row 'cannot_tell' 'warn' ('cannot tell, {0}{1}' -f $LeaseResult.reason, $waiting)
    }
    $sinceBoot = ($NowUtc - $bootStarted).TotalSeconds
    # Turn records from before this boot say nothing about this boot: a turn that the shutdown cut has
    # no recorded end and would otherwise pass for a running turn.
    if ($null -ne $turnBegun -and $turnBegun -lt $bootStarted) { $turnBegun = $null }
    if ($null -ne $turnCompleted -and $turnCompleted -lt $bootStarted) { $turnCompleted = $null }
    # A lock without this fleet run's lease, or this run's lease without a lock file, does not add up.
    # Right after the fleet start it is the first waiter between taking the lock and writing its lease.
    if ($Lock -ceq 'held' -and $null -eq $lease) {
        if ($sinceBoot -lt $BootGraceSeconds) { return & $row 'starting' 'info' ('starting' + $waiting) }
        return & $row 'cannot_tell' 'warn' ('cannot tell, a lock is taken but no lease of this fleet run' + $waiting)
    }
    if ($Lock -ceq 'absent' -and $null -ne $lease) {
        return & $row 'cannot_tell' 'warn' ('cannot tell, a lease of this fleet run but no lock file' + $waiting)
    }

    # A waiter ends when it wakes its lane, so a lane in a turn normally has no waiter. A turn runs when
    # one began and no later end is recorded; a turn with no recorded end is believed for a limited time.
    $turnAge = $null
    $turnRunning = $false
    $turnEnded = $false
    if ($null -ne $turnBegun) {
        $turnAge = ($NowUtc - $turnBegun).TotalSeconds
        $turnEnded = $null -ne $turnCompleted -and $turnCompleted -ge $turnBegun
        $turnRunning = (-not $turnEnded) -and $turnAge -ge 0 -and $turnAge -lt $TurnTrustSeconds
    }
    # What the lane does about its open work: none | working | slow | not_begun (with the row text for slow).
    $progress = 'none'
    $slowText = ''
    $openAge = 0
    # Work left open over a shutdown is old the moment the fleet starts. The limits below count from the
    # boot start for such work, so the first seconds of a boot do not raise an alarm; the text shows the real age.
    $judgedAge = 0
    if ($openCount -gt 0) {
        $openAge = ($NowUtc - $oldestOpen).TotalSeconds
        $judgedAge = [Math]::Min($openAge, [Math]::Max(0, $sinceBoot))
        $covers = $null -ne $turnBegun -and $turnBegun -ge $oldestOpen
        if ($turnRunning) {
            # Either the turn took the request, or the lane is busy in an older turn and the request waits.
            $progress = 'working'
            if ([Math]::Min($turnAge, $judgedAge) -ge $AnswerSeconds) {
                $progress = 'slow'
                $slowText = 'turn began {0} ago, no answer yet' -f (Format-WdWakeGuardAge $turnAge)
            }
        } elseif ($covers -and $turnEnded) {
            $progress = 'working'
            $sinceEnd = ($NowUtc - $turnCompleted).TotalSeconds
            if ($sinceEnd -ge $OpenWorkSeconds) {
                $progress = 'slow'
                $slowText = 'turn ended {0} ago, no answer yet' -f (Format-WdWakeGuardAge $sinceEnd)
            }
        } elseif ($covers) {
            $progress = 'slow'
            $slowText = 'turn began {0} ago, no end recorded, no answer yet' -f (Format-WdWakeGuardAge $turnAge)
        } else {
            $progress = 'not_begun'
        }
    }

    # The age of a request has a limit of its own. A lane that keeps taking other turns can look busy
    # for hours while one request waits; short turns must not keep that row calm.
    $slowState = 'turn_begun_no_answer'
    if ($progress -ceq 'working' -and $judgedAge -ge $RequestAgeSeconds) {
        $progress = 'slow'
        $slowState = 'request_unanswered'
        $slowText = 'a request has waited {0} while turns run' -f (Format-WdWakeGuardAge $openAge)
    }

    if ($Lock -ceq 'held') {
        # The byte probe cannot see who has the lock; the owner record links the lock to a lease. A lease
        # that says "ended", or that the owner record does not name, is not shown to belong to the lock's
        # owner: once the hand-over moment has passed that is "cannot tell", never "listening".
        $stale = ''
        if ($lease.state -ceq 'ended') { $stale = 'the lease says ended' }
        elseif ($LockOwner -ceq 'mismatch') { $stale = 'its owner is another process than the lease names' }
        elseif ($LockOwner -cne 'match') { $stale = 'the lock file names no owner' }
        if ($stale) {
            $oddSince = ConvertTo-WdWakeGuardUtc $HeldWithStaleLeaseSinceUtc
            if ($null -ne $oddSince -and ($NowUtc - $oddSince).TotalSeconds -ge $EndedLeaseGraceSeconds) {
                return & $row 'cannot_tell' 'warn' ('cannot tell, a lock is taken but {0}{1}' -f $stale, $waiting)
            }
            return & $row 'between_waiters' 'info' ('between waiters' + $waiting)
        }
        if ($lease.state -ceq 'quota_wait') {
            if ($null -ne $lease.quota_hold_until_utc) {
                if (($NowUtc - $lease.quota_hold_until_utc).TotalSeconds -ge $MissingWaiterSeconds) {
                    return & $row 'quota_wait' 'warn' ('quota wait was to end at {0}, the waiter still waits{1}' -f (Format-WdWakeGuardClock $lease.quota_hold_until_utc $NowUtc), $waiting)
                }
                return & $row 'quota_wait' 'info' ('waits for quota until {0}{1}' -f (Format-WdWakeGuardClock $lease.quota_hold_until_utc $NowUtc), $waiting)
            }
            return & $row 'quota_wait' 'warn' ('waits for quota, end time not known' + $waiting)
        }
        if ($progress -ceq 'slow') { return & $row $slowState 'warn' ($slowText + $waiting) }
        if ($progress -ceq 'working') { return & $row 'working' 'info' ('working' + $waiting) }
        if ($progress -ceq 'not_begun') {
            if ($judgedAge -ge $OpenWorkSeconds) {
                if (-not $turnsKnown) { return & $row 'waiter_alive_no_turn' 'warn' ('waiter runs, no turn seen' + $waiting) }
                return & $row 'waiter_alive_no_turn' 'alert' ('waiter runs but no turn began' + $waiting)
            }
            return & $row 'waking' 'info' ('waking' + $waiting)
        }
        return & $row 'listening' 'ok' ('listening' + $waiting)
    }

    # No held lock from here on: free or absent.
    if ($null -eq $lease) {
        if ($sinceBoot -lt $BootGraceSeconds) { return & $row 'starting' 'info' ('starting' + $waiting) }
        # "Never came up" needs something to stand on: a lock file that is there and free. A folder with no
        # waiter files at all may be a first start or a wrong folder, so it is "cannot tell".
        if ($Lock -ceq 'absent') { return & $row 'cannot_tell' 'warn' ('cannot tell, no waiter files in the lane folder' + $waiting) }
        return & $row 'never_came_up' 'alert' ('never came up since the fleet start {0} ago{1}' -f (Format-WdWakeGuardAge $sinceBoot), $waiting)
    }
    $errorUtc = $lease.last_turn_error_utc
    if ($null -ne $errorUtc -and $errorUtc -ge $lease.waiter_started_utc -and ($null -eq $turnBegun -or $turnBegun -lt $errorUtc)) {
        $why = ConvertTo-WdWakeGuardCell $lease.last_turn_error_reason 40
        if (-not $why) { $why = 'no reason recorded' }
        return & $row 'turn_failed' 'alert' ('turn failed at {0} ({1}), no waiter{2}' -f (Format-WdWakeGuardClock $errorUtc $NowUtc), $why, $waiting)
    }
    if ($turnRunning) {
        if ($progress -ceq 'slow') { return & $row $slowState 'warn' ($slowText + $waiting) }
        return & $row 'working' 'info' ('working' + $waiting)
    }
    # No waiter and no turn. Count from when the guard first saw that, or from the end of the last turn.
    $missingSince = ConvertTo-WdWakeGuardUtc $WaiterMissingSinceUtc
    if ($null -eq $missingSince) { $missingSince = $NowUtc }
    if ($turnEnded -and $turnCompleted -gt $missingSince -and $turnCompleted -le $NowUtc) { $missingSince = $turnCompleted }
    $missingFor = ($NowUtc - $missingSince).TotalSeconds
    if ($missingFor -lt $MissingWaiterSeconds) { return & $row 'between_waiters' 'info' ('between waiters' + $waiting) }
    $after = ''
    if ($lease.state -ceq 'printing') { $after = ' after a wake print' }
    # Without complete turn records a running turn cannot be ruled out, so that is a warning only.
    $grade = 'alert'
    if (-not $turnsKnown) { $grade = 'warn' }
    return & $row 'no_waiter' $grade ('NO WAITER for {0}{1}{2}' -f (Format-WdWakeGuardAge $missingFor), $after, $waiting)
}

function New-WdWakeGuardTracker {
    return [pscustomobject]@{ MissingSince = @{}; HeldStaleSince = @{}; LastState = @{} }
}

function Get-WdWakeGuardSnapshot {
    <#
    One pass over the lanes: probe, read, decide. Lanes is a list of objects with agent and
    folder (the folder that holds wake-waiter.lock and wake-waiter-lease.json). WorkByAgent
    maps an agent to its Work object; a missing entry means "not known". Returns every row,
    each marked with whether its state or grade changed since the previous pass, so a caller can
    report changes only.
    #>
    param(
        [Parameter(Mandatory)]$Tracker,
        [Parameter(Mandatory)][object[]]$Lanes,
        [Parameter(Mandatory)][DateTime]$NowUtc,
        [string]$FleetRunId = '',
        $BootStartedUtc = $null,
        [hashtable]$WorkByAgent = @{},
        [string[]]$ClosedOnPurpose = @()
    )
    $NowUtc = ConvertTo-WdWakeGuardUtc $NowUtc
    $rows = New-Object Collections.Generic.List[object]
    foreach ($lane in $Lanes) {
        $agent = [string](Get-WdWakeGuardField $lane 'agent')
        $folder = Get-WdWakeGuardField $lane 'folder'
        if ($agent -cnotmatch '\A[a-z][a-z0-9_-]{1,32}\z' -or $folder -isnot [string] -or -not $folder) {
            # A roster entry the guard cannot use still gets a row, so the count never looks complete without it.
            $shown = ConvertTo-WdWakeGuardCell $agent 32
            if (-not $shown) { $shown = '?' }
            # Marked as changed on first sight, like any other row, so a caller that reports changes shows it once.
            $key = 'not valid:' + $shown
            $rows.Add([pscustomobject]@{ agent = $shown; state = 'cannot_tell'; grade = 'warn'
                    text = 'cannot tell, lane name or folder not valid'; changed = (-not $Tracker.LastState.ContainsKey($key)) })
            $Tracker.LastState[$key] = 'cannot_tell'
            continue
        }
        $lock = Test-WdWakeWaiterLock -LockPath (Join-Path $folder 'wake-waiter.lock')
        $leaseResult = Read-WdWakeWaiterLease -LeasePath (Join-Path $folder 'wake-waiter-lease.json') -Agent $agent
        if ($lock -ceq 'held') { $Tracker.MissingSince.Remove($agent) }
        elseif ($lock -cne 'unknown' -and -not $Tracker.MissingSince.ContainsKey($agent)) { $Tracker.MissingSince[$agent] = $NowUtc }
        $lockOwner = 'unknown'
        $heldStale = $false
        if ($lock -ceq 'held' -and $leaseResult.status -ceq 'ok') {
            $owner = Read-WdWakeWaiterLockOwner -LockPath (Join-Path $folder 'wake-waiter.lock')
            $lockOwner = Test-WdWakeLockOwnerIsLease -Owner $owner -Lease $leaseResult.lease
            $heldStale = $leaseResult.lease.state -ceq 'ended' -or $lockOwner -cne 'match'
        }
        if (-not $heldStale) { $Tracker.HeldStaleSince.Remove($agent) }
        elseif (-not $Tracker.HeldStaleSince.ContainsKey($agent)) { $Tracker.HeldStaleSince[$agent] = $NowUtc }
        $work = $null
        if ($WorkByAgent.ContainsKey($agent)) { $work = $WorkByAgent[$agent] }
        $row = Get-WdWakeGuardState -Agent $agent -NowUtc $NowUtc -FleetRunId $FleetRunId -BootStartedUtc $BootStartedUtc `
            -Lock $lock -LeaseResult $leaseResult -Work $work -WaiterMissingSinceUtc $Tracker.MissingSince[$agent] `
            -LockOwner $lockOwner -HeldWithStaleLeaseSinceUtc $Tracker.HeldStaleSince[$agent] `
            -ClosedOnPurpose:($ClosedOnPurpose -ccontains $agent)
        # A row has changed when its state or its grade has: a quota wait that turns from info to warn must
        # reach a caller that reports changes only. The text is left out, because the ages in it move on.
        $mark = $row.state + '/' + $row.grade
        $changed = (-not $Tracker.LastState.ContainsKey($agent)) -or ($Tracker.LastState[$agent] -cne $mark)
        $Tracker.LastState[$agent] = $mark
        $row | Add-Member -NotePropertyName changed -NotePropertyValue $changed
        $rows.Add($row)
    }
    return , $rows.ToArray()
}

function Get-WdWakeGuardLine {
    <#
    The one row for the monitor window: lanes that need the operator first, in full words;
    lanes that are fine only counted. Printable ASCII, capped to the given width.
    #>
    param([object[]]$Rows = @(), [ValidateRange(40, 400)][int]$Width = 160)
    $order = @{ alert = 0; warn = 1; info = 2; ok = 3 }
    if ($null -eq $Rows -or @($Rows).Count -eq 0) { return 'WAKE cannot tell, no lanes given' }
    $sorted = @($Rows | Sort-Object @{ Expression = { $order[[string]$_.grade] } }, @{ Expression = { [string]$_.agent } })
    $fine = @($sorted | Where-Object { $_.grade -ceq 'ok' }).Count
    $attention = @($sorted | Where-Object { $_.grade -ceq 'alert' -or $_.grade -ceq 'warn' }).Count
    $parts = New-Object Collections.Generic.List[string]
    foreach ($row in $sorted) {
        if ($row.grade -ceq 'ok') { continue }
        $parts.Add(('{0}: {1}' -f $row.agent, $row.text))
    }
    # The count of lanes that need the operator is in the head, so a row cut at the width cannot hide it.
    $head = 'WAKE {0}/{1} listening' -f $fine, $sorted.Count
    if ($attention -gt 0) { $head += ', {0} need attention' -f $attention }
    $line = $head
    if ($parts.Count -gt 0) { $line = $head + ' | ' + ($parts -join ' | ') }
    $line = $line -replace '[^\x20-\x7E]', '?'
    if ($line.Length -gt $Width) { $line = $line.Substring(0, $Width - 3) + '...' }
    return $line
}
