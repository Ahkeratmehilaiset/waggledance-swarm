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
    param([string]$Path, [int]$MaxBytes, [string]$ExpectedSha256)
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
            if ($ExpectedSha256) {
                $sha = [Security.Cryptography.SHA256]::Create()
                try { $actual = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '') }
                finally { $sha.Dispose() }
                if ($actual -ine $ExpectedSha256) { throw 'Fleet record SHA-256 mismatch' }
            }
            try {
                return [Text.UTF8Encoding]::new($false, $true).GetString($bytes) | ConvertFrom-Json -ErrorAction Stop
            } catch {
                throw [IO.InvalidDataException]::new('Invalid fleet record JSON', $_.Exception)
            }
        } finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
}

function Assert-WdWakeWaiterGeneration {
    param([Parameter(Mandatory)]$Session)
    if ((Read-WdWakeFleetJson $Session.GenerationPath 4096).generation -cne $Session.LogGeneration) {
        throw 'Fleet log generation changed during wake observation'
    }
}

# The deployed lane and static roster identify the control directory and original
# lane lock independently of the optional index record. Nothing here creates a file.
function Get-WdPairedWakeControl {
    param([string]$Agent, [string]$RuntimeRoot, [string]$FleetPin)
    $run = [string]$env:WD_PAIRED_WAKE_RUN_ID
    if ($run -cnotmatch '\A[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}\z' -or
        $run -cne $env:AGENT_BRIDGE_RUN_ID -or $run -cne $env:AGENT_BRIDGE_SESSION_ID -or
        $Agent -cne $env:AGENT_BRIDGE_AGENT -or !$env:AGENT_BRIDGE_AGENT_UUID -or
        $FleetPin -notmatch '\A[0-9a-f]{64}\z') { throw 'Paired wake identity unavailable' }
    $roster = Read-WdWakeFleetJson (Join-Path $env:WD_BRIDGE_BUNDLE_ROOT 'wd-fleet.json') 1048576 $FleetPin
    $lane = @($roster.lanes | Where-Object { $_.agent -ceq $Agent })
    if ($roster.schema_version -ne 2 -or $lane.Count -ne 1 -or
        $lane[0].agent_uuid -ine $env:AGENT_BRIDGE_AGENT_UUID -or
        $RuntimeRoot -ine $roster.runtime_root -or $env:AGENT_BRIDGE_RUNTIME_ROOT -ine $RuntimeRoot) {
        throw 'Paired wake roster does not identify this lane'
    }
    [void](Get-WdWakeDirectory $RuntimeRoot)
    $laneDir = Get-WdWakeDirectory (Join-Path $lane[0].worktree '.codex-audit')
    if ($env:WD_AGENT_CURRENT_STATE -ine (Join-Path $laneDir 'wd-current-state.json')) {
        throw 'Paired wake worktree does not match the lane'
    }
    $controlDir = Get-WdWakeDirectory (Join-Path $roster.handshake_root $run)
    return [pscustomobject]@{Agent=$Agent; LaneDirectory=$laneDir; FleetDirectory=$controlDir; RunId=$run
        StopPath=(Get-WdWakeWaiterStopPath $controlDir $run); Lock=$null}
}

function Open-WdPairedCanonicalReader {
    param([Parameter(Mandatory)]$Control)
    if (Test-WdWakeWaiterStop $Control) { throw [OperationCanceledException]::new('Fleet stop requested') }
    $lockPath = Join-Path $Control.LaneDirectory 'wake-waiter.lock'
    if ([IO.File]::GetAttributes($lockPath) -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
        throw 'Paired wake requires the pre-provisioned regular lane lock'
    }
    try { $Control.Lock = [IO.File]::Open($lockPath, 'Open', 'Read', 'None') }
    catch {
        if ((Test-WdWakeWaiterLock $lockPath) -ceq 'held') {
            # The OS reports an active byte-range lock. No PID inference is needed.
            throw 'Paired wake lane already has a live waiter lock'
        }
        throw 'Paired wake lock ownership unknown'
    }
    try {
        if (Test-WdWakeWaiterStop $Control) { throw [OperationCanceledException]::new('Fleet stop requested') }
    } catch { $Control.Lock.Dispose(); $Control.Lock=$null; throw }
}

function Test-WdPairedIndexInputsPresent {
    param($Control, [string]$FleetDirectory, [string]$LaneDirectory, [string]$RunId, [string]$SessionId,
        [string]$FleetPin, [string]$LogGeneration)
    if ($Control.FleetDirectory -ine $FleetDirectory -or $Control.LaneDirectory -ine $LaneDirectory -or
        $Control.RunId -cne $RunId -or $Control.RunId -cne $SessionId) {
        throw 'Indexed wake input conflicts with independent paired control'
    }
    $available = $true
    foreach ($file in 'wake-fleet.json','wake-log-generation.json') {
        # Only absent optional files or undecodable JSON are availability faults.
        # Unsafe paths, access failures and conflicting readable pins stay fatal.
        $pin = if ($file -ceq 'wake-fleet.json') { $FleetPin }
        try { $record = Read-WdWakeFleetJson (Join-Path $Control.FleetDirectory $file) 65536 $pin }
        catch [IO.FileNotFoundException] { $available = $false; continue }
        catch [IO.InvalidDataException] { $available = $false; continue }
        if ($file -ceq 'wake-log-generation.json') {
            if ($record.generation -cne $LogGeneration) { throw 'Indexed wake log generation mismatch' }
        } else {
            $owners = @($record.lanes | Where-Object { $_.agent -ceq $Control.Agent })
            if ($record.schema -cne 'wd.wake-fleet.v1' -or $record.fleet_run_id -cne $RunId -or
                $owners.Count -ne 1 -or $owners[0].folder -ine $LaneDirectory) {
                throw 'Indexed wake run or lane conflicts with independent paired control'
            }
        }
    }
    return $available
}

# Read-only validation of one lane's fleet record and log generation without
# taking a waiter lock, writing a lease, or checking the stop marker. Shared by
# Open-WdWakeWaiterLease and parent-side unpaired indexed preflight.
function Read-WdWakeFleetMetadata {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][ValidateScript({ $_ -cmatch '\A[a-z][a-z0-9_-]{1,32}\z' })][string]$Agent,
        [Parameter(Mandatory)][ValidateLength(1,128)][string]$FleetRunId,
        [Parameter(Mandatory)][string]$FleetDirectory,
        [ValidatePattern('\A[0-9A-Fa-f]{64}\z')][string]$FleetRecordSha256,
        [switch]$RequirePinnedStartupCursor,
        [ValidatePattern('\A[0-9a-f]{32}\z')][string]$ExpectedLogGeneration
    )
    $laneDirectory = Get-WdWakeDirectory $Directory
    $stopDirectory = Get-WdWakeDirectory $FleetDirectory
    $fleet = Read-WdWakeFleetJson (Join-Path $stopDirectory 'wake-fleet.json') 65536 $FleetRecordSha256
    if ($RequirePinnedStartupCursor -and $fleet.PSObject.Properties['startup_cursor'] -and !$FleetRecordSha256) {
        throw 'The startup cursor requires a pinned fleet record'
    }
    $startupCursor = $null
    if ($FleetRecordSha256) {
        $startupCursor = $fleet.startup_cursor
        if ($null -eq $startupCursor) { throw 'Pinned fleet record has no startup cursor' }
    }
    if ($fleet -isnot [pscustomobject] -or $fleet.schema -isnot [string] -or
        $fleet.schema -cne 'wd.wake-fleet.v1' -or $fleet.fleet_run_id -isnot [string] -or
        $fleet.fleet_run_id -cne $FleetRunId -or [IO.Path]::GetFileName($stopDirectory) -cne $FleetRunId -or
        $fleet.lanes -isnot [array] -or $fleet.lanes.Count -gt 32) {
        throw 'Unexpected fleet record'
    }
    $publication = $fleet.PSObject.Properties['index_publication']
    $awaitingFirstPublication = $null -ne $publication -and $publication.Value -is [string] -and
        $publication.Value -ceq 'wd.wake-index-state.v1'
    if ($FleetRecordSha256 -and !$awaitingFirstPublication) { throw 'Pinned startup cursor requires the index publication contract' }
    $mine = @($fleet.lanes | Where-Object { $_.agent -is [string] -and $_.agent -ceq $Agent })
    if ($mine.Count -ne 1 -or $mine[0].folder -isnot [string] -or
        ![string]::Equals($mine[0].folder, $laneDirectory, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Waiter lane directory does not match the fleet record'
    }
    $generationPath = Join-Path $stopDirectory 'wake-log-generation.json'
    $generation = (Read-WdWakeFleetJson $generationPath 4096).generation
    if ($generation -isnot [string] -or $generation -cnotmatch '\A[0-9a-f]{32}\z') {
        throw 'Invalid fleet log generation'
    }
    if ($ExpectedLogGeneration -and $generation -cne $ExpectedLogGeneration) {
        throw 'Indexed wake log generation mismatch'
    }
    return [pscustomobject]@{
        LaneDirectory = $laneDirectory
        StopDirectory = $stopDirectory
        GenerationPath = $generationPath
        LogGeneration = $generation
        AwaitingFirstPublication = $awaitingFirstPublication
        StartupCursor = $startupCursor
    }
}

function Open-WdWakeWaiterLease {
    [CmdletBinding(DefaultParameterSetName='Independent')]
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][ValidateScript({ $_ -cmatch '\A[a-z][a-z0-9_-]{1,32}\z' })][string]$Agent,
        [Parameter(Mandatory)][ValidateLength(1,128)][string]$FleetRunId,
        [Parameter(Mandatory)][ValidateLength(1,128)][string]$SessionGeneration,
        [Parameter(ParameterSetName='Independent')][string]$StopDirectory,
        [Parameter(ParameterSetName='Fleet')][ValidatePattern('\A[0-9A-Fa-f]{64}\z')][string]$FleetRecordSha256,
        [Parameter(ParameterSetName='Fleet')][switch]$RequirePinnedStartupCursor,
        [Parameter(ParameterSetName='Fleet')][ValidatePattern('\A[0-9a-f]{32}\z')][string]$ExpectedLogGeneration,
        [Parameter(ParameterSetName='Fleet',Mandatory)][string]$FleetDirectory
    )
    $generationPath = $null
    $generation = $null
    $awaitingFirstPublication = $false
    $startupCursor = $null
    if ($PSCmdlet.ParameterSetName -eq 'Fleet') {
        $metaArgs = @{
            Directory = $Directory
            Agent = $Agent
            FleetRunId = $FleetRunId
            FleetDirectory = $FleetDirectory
        }
        if ($PSBoundParameters.ContainsKey('FleetRecordSha256')) { $metaArgs.FleetRecordSha256 = $FleetRecordSha256 }
        if ($RequirePinnedStartupCursor) { $metaArgs.RequirePinnedStartupCursor = $true }
        if ($PSBoundParameters.ContainsKey('ExpectedLogGeneration')) { $metaArgs.ExpectedLogGeneration = $ExpectedLogGeneration }
        $meta = Read-WdWakeFleetMetadata @metaArgs
        $laneDirectory = $meta.LaneDirectory
        $StopDirectory = $meta.StopDirectory
        $generationPath = $meta.GenerationPath
        $generation = $meta.LogGeneration
        $awaitingFirstPublication = $meta.AwaitingFirstPublication
        $startupCursor = $meta.StartupCursor
    } else {
        $laneDirectory = Get-WdWakeDirectory $Directory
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
        AwaitingFirstPublication = $awaitingFirstPublication
        StartupCursor = $startupCursor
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
    try { $reply = ConvertFrom-Json -InputObject $lines[0] -ErrorAction Stop }
    catch { throw [IO.InvalidDataException]::new('Malformed indexed reader JSON') }
    if ($reply.schema -cne 'wd.wake-dispatch-read.v1' -or $reply.authority_effect -cne 'none' -or
        ($code -eq 1 -and ($reply.coverage -cne 'unknown' -or $null -ne $reply.result -or !$reply.reason)) -or
        ($code -eq 0 -and ($reply.coverage -cne 'known' -or $null -eq $reply.result -or
            $reply.query.request_id -cne $RequestId -or $reply.query.responder -cne $Session.Agent))) {
        throw 'Unexpected indexed reader response'
    }
    return $lines[0]
}

# One look at this run's index state for the wait below. Kind is 'ready' (with the committed
# boundary), 'transient' (a publication is running, or the record is being replaced at this
# moment) or 'final' (nothing here says the state will change). A record of another run or
# generation and filesystem integrity or access failures throw. A malformed
# optional publication supplies no indexed evidence.
function Get-WdWakeIndexView {
    param([Parameter(Mandatory)]$Session)
    $state = $null
    $directory = $null
    $firstPublication = $Session.PSObject.Properties['AwaitingFirstPublication']
    try {
        $directory = Get-WdWakeDirectory (Join-Path (Split-Path -Parent $Session.GenerationPath) 'wake-index')
        $state = Read-WdWakeFleetJson (Join-Path $directory 'state.json') 4096
    } catch [IO.InvalidDataException] {
        # Only the optional publication was malformed. The fleet record, generation,
        # lane lease and stop marker are separate, mandatory controls.
        return [pscustomobject]@{Kind='final'; Reason='Unreadable wake index state for this fleet run'}
    } catch {
        $base = $_.Exception.GetBaseException()
        if ($base -is [IO.FileNotFoundException] -or $base -is [IO.DirectoryNotFoundException] -or
            $base -is [Management.Automation.ItemNotFoundException]) {
            if ($null -ne $firstPublication -and $firstPublication.Value) {
                return [pscustomobject]@{Kind='transient'; Reason='waiting for the first index publication'}
            }
            return [pscustomobject]@{Kind='final'; Reason='no wake index state record for this fleet run'}
        }
        # The publisher replaces the record atomically; an open can meet the replacement itself.
        if (($base -is [IO.IOException] -or $base -is [UnauthorizedAccessException]) -and
            (($base.HResult -band 65535) -in 5,32,33)) {
            return [pscustomobject]@{Kind='transient'; Reason='the index state record is being replaced'}
        }
        throw 'Unreadable wake index state for this fleet run'
    }
    if ($state -isnot [pscustomobject]) { throw 'Unreadable wake index state for this fleet run' }
    $field = @{}
    foreach ($name in 'schema','fleet_run_id','generation','state','boundary') {
        $property = $state.PSObject.Properties[$name]
        $field[$name] = if ($null -ne $property) { $property.Value }
    }
    if ($field.schema -isnot [string] -or $field.schema -cne 'wd.wake-index-state.v1' -or
        $field.fleet_run_id -isnot [string] -or $field.fleet_run_id -cne $Session.FleetRunId -or
        $field.generation -isnot [string] -or $field.generation -cne $Session.LogGeneration) {
        throw 'Wake index state does not belong to this fleet run'
    }
    if ($field.state -isnot [string]) {
        return [pscustomobject]@{Kind='final'; Reason='Unreadable wake index state for this fleet run'}
    }
    if ($null -ne $firstPublication) { $firstPublication.Value = $false }
    if ($field.state -ceq 'building') {
        return [pscustomobject]@{Kind='transient'; Reason='an index publication is running'}
    }
    if ($field.state -ceq 'awaiting_append') {
        if ($state.PSObject.Properties['boundary']) {
            return [pscustomobject]@{Kind='final'; Reason='Unreadable wake index state: incomplete row has a boundary'}
        }
        return [pscustomobject]@{Kind='transient'; Reason='waiting for the end of the last log row'}
    }
    if ($field.state -cne 'ready') {
        $word = if ($field.state -cmatch '\A[a-z_]{1,32}\z') { $field.state } else { 'not recognized' }
        return [pscustomobject]@{Kind='final'; Reason="wake index state is $word"}
    }
    $boundary = $field.boundary
    $log = if ($boundary -is [pscustomobject] -and $boundary.PSObject.Properties['log']) { $boundary.log }
    $snapshot = if ($null -ne $log -and $boundary.PSObject.Properties['snapshot_id']) { $boundary.snapshot_id }
    $offset = if ($log -is [pscustomobject] -and $log.PSObject.Properties['offset']) { $log.offset }
    if (($snapshot -isnot [int] -and $snapshot -isnot [long]) -or $snapshot -lt 1 -or
        ($offset -isnot [int] -and $offset -isnot [long]) -or $offset -lt 0) {
        return [pscustomobject]@{Kind='final'; Reason='Unreadable wake index state for this fleet run'}
    }
    return [pscustomobject]@{Kind='ready'; Reason=''; Boundary=$boundary; Snapshot=[long]$snapshot
        Offset=[long]$offset; IndexPath=(Join-Path $directory 'index.sqlite')}
}

# Wait, inside one deadline, until this run's publisher has committed a boundary that covers
# the request row, then read once at that boundary. Read-WdWakeWaiterRequest stays the single
# read; this is the path for a request that has just been appended.
#
#   -CoverOffset        log offset just past the request row, as the waiter's own reader saw
#                       it. The row is covered when the committed boundary has reached it.
#   -DeadlineTimestamp  a value on the scale of [Diagnostics.Stopwatch]::GetTimestamp(), for
#                       example GetTimestamp() + 8 * [Diagnostics.Stopwatch]::Frequency.
#
# Waited for, until the deadline: a publication that is running, a record that is being
# replaced, a boundary that has not reached the row, and a boundary that a newer publication
# replaced under a read. Nothing else is tried again: a read at a covering boundary that
# answers unknown (absent request, revision or responder, a binding or key conflict, a changed
# log) is returned as it is, at once. The fleet stop, a record of another run or generation
# and an unexpected reader answer throw, as in the single read.
#
# The read runs beside the caller so that the deadline also ends the wait for a slow wrapper
# call. Such a read is left to finish, nothing is ended from here, and until it has returned
# no further read is started for this session.
#
# Returns Status ('known' or 'unavailable'), Reason, Expired (the deadline ended the wait),
# Wire (the reader's own JSON when a read returned), Reads, BoundaryOffset (last committed
# offset seen) and WaitedMilliseconds.
function Wait-WdWakeWaiterRequest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]$Session,
        [Parameter(Mandatory)][string]$LogPath,
        [Parameter(Mandatory)][string]$RequestId,
        [Parameter(Mandatory)][AllowNull()][AllowEmptyString()]$Revision,
        [Parameter(Mandatory)][ValidateRange(0,[long]::MaxValue)][long]$CoverOffset,
        [Parameter(Mandatory)][long]$DeadlineTimestamp,
        [ValidateRange(10,1000)][int]$PollMilliseconds = 50
    )
    $ErrorActionPreference = 'Stop'
    if ($Session.Lock -isnot [IO.FileStream] -or !$Session.Lock.CanWrite -or !$Session.GenerationPath) {
        throw 'Indexed read requires an open fleet waiter'
    }
    if (!$Session.PSObject.Properties['PendingRead']) {
        $Session | Add-Member -NotePropertyName PendingRead -NotePropertyValue $null
    }
    $began = [Diagnostics.Stopwatch]::GetTimestamp()
    $frequency = [double][Diagnostics.Stopwatch]::Frequency
    $answer = [ordered]@{Status='unavailable'; Reason=''; Expired=$false; Wire=$null; Reads=0
        BoundaryOffset=$null; WaitedMilliseconds=0}
    $replaced = $null
    while ($true) {
        if (Test-WdWakeWaiterStop $Session) { throw [OperationCanceledException]::new('Fleet stop requested') }
        $why = $null
        $view = $null
        if ($null -ne $Session.PendingRead) {
            if ($Session.PendingRead.Handle.IsCompleted) {
                $Session.PendingRead.Shell.Dispose()
                $Session.PendingRead = $null
            } else { $why = 'an earlier read has not returned' }
        }
        if (!$why) {
            $view = Get-WdWakeIndexView $Session
            if ($view.Kind -ceq 'transient') { $why = $view.Reason }
            elseif ($view.Kind -ceq 'ready') {
                $answer.BoundaryOffset = $view.Offset
                if ($view.Offset -lt $CoverOffset) {
                    $why = "the committed boundary at $($view.Offset) has not reached the row at $CoverOffset"
                } elseif ($null -ne $replaced -and $replaced.Snapshot -eq $view.Snapshot) {
                    # The record still names the boundary the index no longer has.
                    $answer.Reason = $replaced.Reason
                    $answer.Wire = $replaced.Wire
                    break
                }
            } else {
                $answer.Reason = $view.Reason
                break
            }
        }
        $left = $DeadlineTimestamp - [Diagnostics.Stopwatch]::GetTimestamp()
        if ($left -le 0) {
            $answer.Expired = $true
            $answer.Reason = 'deadline reached: ' + $(if ($why) { $why } else { 'no time left to start the read' })
            break
        }
        if ($why) {
            [Threading.Thread]::Sleep([int][Math]::Min($PollMilliseconds, [Math]::Ceiling($left * 1000 / $frequency)))
            continue
        }
        $initial = [Management.Automation.Runspaces.InitialSessionState]::CreateDefault()
        foreach ($name in 'Read-WdWakeWaiterRequest','Test-WdWakeWaiterStop') {
            $initial.Commands.Add([Management.Automation.Runspaces.SessionStateFunctionEntry]::new(
                $name, (Get-Item -LiteralPath "function:$name").Definition))
        }
        $shell = [powershell]::Create($initial)
        $handle = $null
        try {
            [void]$shell.AddCommand('Read-WdWakeWaiterRequest').AddParameter('Session', $Session).
                AddParameter('Boundary', $view.Boundary).AddParameter('IndexPath', $view.IndexPath).
                AddParameter('LogPath', $LogPath).AddParameter('RequestId', $RequestId).
                AddParameter('Revision', $Revision)
            $handle = $shell.BeginInvoke()
        } catch { $shell.Dispose(); throw }
        $answer.Reads++
        $left = $DeadlineTimestamp - [Diagnostics.Stopwatch]::GetTimestamp()
        $wait = if ($left -le 0) { 0 } else { [int][Math]::Min([int]::MaxValue, [Math]::Ceiling($left * 1000 / $frequency)) }
        if (!$handle.AsyncWaitHandle.WaitOne($wait)) {
            $Session.PendingRead = [pscustomobject]@{Shell=$shell; Handle=$handle}
            if (Test-WdWakeWaiterStop $Session) { throw [OperationCanceledException]::new('Fleet stop requested') }
            $answer.Expired = $true
            $answer.Reason = 'deadline reached: the read at the committed boundary has not returned'
            break
        }
        $lines = $null
        try { $lines = @($shell.EndInvoke($handle)) }
        catch {
            if (Test-WdWakeWaiterStop $Session) { throw [OperationCanceledException]::new('Fleet stop requested') }
            $cause = $_.Exception.GetBaseException()
            if ($cause -is [IO.InvalidDataException]) {
                $answer.Reason = $cause.Message
                break
            }
            throw $cause.Message
        } finally { $shell.Dispose() }
        if (Test-WdWakeWaiterStop $Session) { throw [OperationCanceledException]::new('Fleet stop requested') }
        if ($lines.Count -ne 1 -or $lines[0] -isnot [string]) { throw 'Unexpected indexed reader output' }
        $wire = [string]$lines[0]
        $reply = ConvertFrom-Json -InputObject $wire
        if ($reply.coverage -ceq 'known') {
            # The index may already include later appends. Only the complete
            # request row must fit the waiter's cursor; newer controls still apply.
            $row = $reply.result.request
            if ($null -eq $row -or !$row.PSObject.Properties['offset'] -or !$row.PSObject.Properties['length'] -or
                ($row.offset -isnot [long] -and $row.offset -isnot [int]) -or $row.offset -lt 0 -or
                ($row.length -isnot [long] -and $row.length -isnot [int]) -or $row.length -lt 1) {
                $answer.Reason = 'Invalid indexed request byte span'
                break
            }
            if ($row.length -gt ($CoverOffset - $row.offset)) {
                $answer.Reason = 'indexed request is outside the observed log prefix'
                break
            }
            $answer.Status = 'known'
            $answer.Wire = $wire
            break
        }
        if ($reply.reason -ceq 'pinned index boundary is unavailable') {
            $replaced = [pscustomobject]@{Snapshot=$view.Snapshot; Reason=[string]$reply.reason; Wire=$wire}
            continue
        }
        $answer.Reason = [string]$reply.reason
        $answer.Wire = $wire
        break
    }
    $answer.WaitedMilliseconds = [long](([Diagnostics.Stopwatch]::GetTimestamp() - $began) * 1000 / $frequency)
    return [pscustomobject]$answer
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
