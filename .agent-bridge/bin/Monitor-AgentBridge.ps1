#requires -Version 5.1
<#
.SYNOPSIS
    Cursor-based bridge event monitor for active agent sessions.

.DESCRIPTION
    Tails shared/events.jsonl by an identity-bound byte cursor and prints only
    new substantive events. This is the chat/terminal-facing companion to
    the wake-file substrate: Watch-Bridge.ps1 tells an agent that something
    arrived, while this script shows exactly what arrived without replaying
    old history on every poll.

    By default, a new state file initializes to the current end of the
    event stream. That avoids historical floods after a restart. Pass
    -ReplayExisting only for audits where historical output is intended.

    Substantive excludes infrastructure traffic and ACK-only messages:
    heartbeat, liveness, wake_request, and message/received|seen|acknowledged.
    With -TargetedOnly -IncludeWakeRequests (agent inbox mode), apply the
    shared wake policy and suppress identical events within this process's
    last 4096 emitted events. Human/dashboard mode retains informational rows.

    The indexed route is opt-in: it is on only when the five -Wake* names of
    one fleet run are given, and only for the agent inbox. The monitor then
    holds the lane's pinned waiter lease and asks the pinned bounded index
    reader about each bound request addressed to -Agent before it prints it.
    A request is printed when the reader knows exactly that event, inside the
    log prefix this monitor read, for this log generation, and does not
    report it closed. A request the reader reports closed is not printed.
    Rows that are not bound requests - controls, answers, closeouts - never
    wait for the index: they are printed first, before any indexed read of
    their page. A page is consumed, and the cursor saved, only when every
    bound request in it was printed or reported closed. While the index does
    not cover a row yet, the page is read again at the next poll, for at most
    -WakeHoldLimitMilliseconds counted from its first read. After that, and at
    once for any answer the reader cannot stand behind, the request is printed
    the ordinary way and one reason line goes to the error stream: the index
    can delay a wake or skip a closed request, never lose a wake. After three
    requests in a row that were not covered in time, this monitor sets the
    index aside and prints bound requests the ordinary way until it ends.
    An authenticated paired restore can use the registered canonical cursor,
    fleet stop marker and an exclusive read-only handle on the original lane
    lock when optional startup records or the index wrapper are unavailable.
    A conflicting readable pin, cursor or run identity still ends the monitor.
    Outside that paired restore the monitor ends with an error when indexed
    inputs cannot be trusted or owned (pins, anchor, fleet record hash, log
    generation, startup cursor, or a lane lease another waiter has): no
    second, unverified reader. With -WakeFleetRecordSha256 the fleet record is bound by
    that hash and a monitor without saved progress starts at the fleet's
    startup cursor, so requests written between the fleet start and the
    monitor start are delivered; saved progress on the same log, at or after
    that cursor, is kept. The fleet end marker ends the monitor quietly.
    An explicitly paired canonical inbox also checks its stop marker and takes
    the original lane lock. Other monitors retain their existing defaults.

    -ExitAfterDelivery makes the agent inbox monitor end with exit 0 after
    the first poll that printed anything: the exiting background command
    that wakes a Grok or Gemini lane. Rows printed while their page is still
    unconsumed are remembered in <StatePath>.printed.json, so the next run
    does not print them again and does not end at once on them.

.PARAMETER Agent
    The local agent running the monitor. Own emissions are ignored.

.PARAMETER FromAgent
    Optional sender filter. For Codex watching Claude, use -FromAgent claude.

.PARAMETER TargetedOnly
    If set, emit only events whose `to` field targets -Agent. By default the
    monitor shows all substantive events from -FromAgent so claims/done events
    without a `to` still surface.

.PARAMETER StatePath
    Optional cursor file path. Defaults to
    <bridgeRoot>/shared/monitor_<agent>[_from_<from>].cursor.json.

.PARAMETER MaxIterations
    0 means run forever. A positive value makes the monitor testable.

.PARAMETER ExitAfterDelivery
    Agent inbox only: end after the first poll that printed rows.

.PARAMETER WakeReadBudgetMilliseconds
    Indexed route: the deadline of one indexed read, counted from its start.

.PARAMETER WakeHoldLimitMilliseconds
    Indexed route: how long one page may wait for the index to cover its
    bound requests, from its first read, before they are printed the ordinary
    way. 0 prints them after one read that ends at once.

.PARAMETER WakeFleetRecordSha256
    Indexed route: SHA-256 of the run's wake-fleet.json. Binds the record and
    makes its startup cursor the start position when no progress is saved.
#>
[CmdletBinding(DefaultParameterSetName='Legacy')]
param(
    [Parameter(Mandatory)]
    [ValidateScript({ $_ -cmatch '^[a-z][a-z0-9_-]{1,32}$' })]
    [string] $Agent,

    [ValidateScript({ $_ -eq '' -or $_ -cmatch '^[a-z][a-z0-9_-]{1,32}$' })]
    [string] $FromAgent = '',

    [int] $PollIntervalMs = 10000,
    [int] $MaxIterations = 0,
    [string] $StatePath = '',
    [string] $RuntimeRoot = '',

    [switch] $ReplayExisting,
    [switch] $TargetedOnly,
    # Agent inbox monitors must include addressed task wake requests. Keep the
    # historical dashboard default quiet unless this is explicitly selected.
    [switch] $IncludeWakeRequests,
    [switch] $Json,
    [switch] $ExitAfterDelivery,
    [switch] $EmitBacklogStatusStderr,

    [Parameter(Mandatory, ParameterSetName='Indexed')][string] $WakeFleetDirectory,
    [Parameter(Mandatory, ParameterSetName='Indexed')][string] $WakeLaneDirectory,
    [Parameter(Mandatory, ParameterSetName='Indexed')][string] $WakeFleetRunId,
    [Parameter(Mandatory, ParameterSetName='Indexed')][ValidatePattern('^[0-9a-f]{32}$')]
    [string] $WakeLogGeneration,
    [Parameter(Mandatory, ParameterSetName='Indexed')][string] $WakeSessionGeneration,
    [Parameter(ParameterSetName='Indexed')][ValidateRange(1,10000)]
    [int] $WakeReadBudgetMilliseconds = 8000,
    [Parameter(ParameterSetName='Indexed')][ValidateRange(0,3600000)]
    [int] $WakeHoldLimitMilliseconds = 10000,
    [Parameter(ParameterSetName='Indexed')][ValidatePattern('\A[0-9A-Fa-f]{64}\z')]
    [string] $WakeFleetRecordSha256
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# Indexed route. The installed monitor, the waiter library, its guard and the
# bridge wrapper must be the files the externally anchored manifest pins.
function Get-VerifiedMonitorWaiterPath {
    param([switch]$PairedCanonical)
    $anchor = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
    if ($anchor -notmatch '\A[0-9a-f]{64}\z' -or
        [string]$env:WD_BRIDGE_BUNDLE_ROOT -notmatch '\A[A-Za-z]:[\\/]') {
        throw 'Indexed monitor requires a launcher bundle and external manifest anchor'
    }
    $bundle = [IO.Path]::GetFullPath($env:WD_BRIDGE_BUNDLE_ROOT).TrimEnd('\')
    if ($PSScriptRoot -ine (Join-Path $bundle 'tools-bootstrap/.agent-bridge/bin') -or
        (!$PairedCanonical -and $env:WD_BRIDGE_PYTHON_WRAPPER -ine (Join-Path $bundle 'Invoke-WdBridgePython.ps1'))) {
        throw 'Indexed monitor requires the installed monitor and bridge wrapper'
    }

    $manifestPath = Join-Path $bundle 'deployment-manifest.json'
    $stream = [IO.File]::Open($manifestPath, 'Open', 'Read', 'Read')
    try {
        $size = $stream.Length
        if ($size -lt 1 -or $size -gt 4194304) { throw 'Invalid indexed monitor manifest size' }
        $reader = [IO.BinaryReader]::new($stream)
        try { $bytes = $reader.ReadBytes([int]$size) } finally { $reader.Dispose() }
        if ($bytes.Length -ne $size) { throw 'Truncated indexed monitor manifest' }
    } finally { $stream.Dispose() }
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $hash = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '') }
    finally { $sha.Dispose() }
    if ($hash -ine $anchor) { throw 'Indexed monitor manifest anchor mismatch' }
    $manifest = ([Text.UTF8Encoding]::new($false, $true).GetString($bytes).TrimStart([char]0xFEFF)) | ConvertFrom-Json
    if ($manifest.schema_version -ne 1 -or $manifest.files -isnot [pscustomobject]) {
        throw 'Invalid indexed monitor deployment manifest'
    }

    $lease = 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
    foreach ($relative in @('tools-bootstrap/.agent-bridge/bin/Monitor-AgentBridge.ps1',
            'tools-bootstrap/.agent-bridge/bin/BridgeIncrementalReader.ps1',
            'tools-bootstrap/.agent-bridge/bin/BridgeEventClassifier.ps1',
            'tools-bootstrap/.agent-bridge/bin/BridgeRequestContract.ps1',
            $lease, 'tools-bootstrap/tools/wd_wake_guard.ps1', 'Invoke-WdBridgePython.ps1')) {
        if ($PairedCanonical -and $relative -ceq 'Invoke-WdBridgePython.ps1') { continue }
        $pin = $manifest.files.PSObject.Properties[$relative]
        $item = Join-Path $bundle $relative
        if ($null -eq $pin -or $pin.Value -isnot [string] -or
            (Get-FileHash -LiteralPath $item -Algorithm SHA256).Hash -ine $pin.Value) {
            throw "Indexed monitor pin mismatch for $relative"
        }
    }
    if ($PairedCanonical) {
        $relative = 'tools-bootstrap/.agent-bridge/bin/BridgeLogReader.ps1'
        $pin = $manifest.files.PSObject.Properties[$relative]
        if ($null -eq $pin -or (Get-FileHash -LiteralPath (Join-Path $bundle $relative)).Hash -ine $pin.Value) {
            throw 'Paired canonical reader pin mismatch'
        }
        $fleetPin = $manifest.files.PSObject.Properties['wd-fleet.json']
        if ($null -eq $fleetPin -or $fleetPin.Value -notmatch '\A[0-9a-f]{64}\z') { throw 'Paired wake roster pin missing' }
        $script:pairedFleetPin = [string]$fleetPin.Value
        $relative = 'Invoke-WdBridgePython.ps1'
        $expectedWrapper = Join-Path $bundle $relative
        $wrapperPin = $manifest.files.PSObject.Properties[$relative]
        $script:pairedWrapperValid = $null -ne $wrapperPin -and $env:WD_BRIDGE_PYTHON_WRAPPER -ieq $expectedWrapper -and
            [IO.File]::Exists($expectedWrapper) -and (Get-FileHash -LiteralPath $expectedWrapper).Hash -ieq $wrapperPin.Value
    }
    return Join-Path $bundle $lease
}

$bridgeRoot = if ($RuntimeRoot) {
    $RuntimeRoot
} elseif ($env:AGENT_BRIDGE_RUNTIME_ROOT) {
    [string]$env:AGENT_BRIDGE_RUNTIME_ROOT
} else {
    Split-Path -Parent $PSScriptRoot
}
$pairedControl = $null
if ($TargetedOnly -and $IncludeWakeRequests -and $env:WD_PAIRED_WAKE_RUN_ID) {
    . (Get-VerifiedMonitorWaiterPath -PairedCanonical)
    $pairedControl = Get-WdPairedWakeControl $Agent $bridgeRoot $pairedFleetPin
    [void](Get-WdWakeDirectory (Join-Path $bridgeRoot 'shared'))
    if (Test-WdWakeWaiterStop $pairedControl) { return }
}
if (-not (Test-Path -LiteralPath $bridgeRoot -PathType Container)) {
    [void](New-Item -ItemType Directory -Path $bridgeRoot -Force -ErrorAction Stop)
}

$sharedDir = Join-Path $bridgeRoot 'shared'
if (-not (Test-Path -LiteralPath $sharedDir -PathType Container)) {
    [void](New-Item -ItemType Directory -Path $sharedDir -Force -ErrorAction Stop)
}
$eventsPath = Join-Path $sharedDir 'events.jsonl'
. (Join-Path $PSScriptRoot 'BridgeIncrementalReader.ps1')

if (-not $StatePath) {
    $suffix = if ($FromAgent) { "_from_$FromAgent" } else { '' }
    $StatePath = Join-Path $sharedDir ("monitor_{0}{1}.cursor.json" -f $Agent, $suffix)
}

$classifier = Join-Path $PSScriptRoot 'BridgeEventClassifier.ps1'
if (Test-Path -LiteralPath $classifier -PathType Leaf) {
    . $classifier
}
$agentInbox = $TargetedOnly -and $IncludeWakeRequests
if ($agentInbox) {
    if (-not (Get-Command Test-BridgeWakeEligible -ErrorAction SilentlyContinue)) {
        throw 'Monitor-AgentBridge: agent inbox requires the shared wake classifier'
    }
    . (Join-Path $PSScriptRoot 'BridgeRequestContract.ps1')
}

function Get-EventTargetsLocal {
    param([Parameter(Mandatory)] [object] $Event)

    if (Get-Command Get-BridgeEventTargets -ErrorAction SilentlyContinue) {
        return @(Get-BridgeEventTargets -Event $Event)
    }
    if (-not $Event.PSObject.Properties['to']) { return @() }
    $to = [string]$Event.to
    if (-not $to) { return @() }
    return @(
        ($to -split ',') |
            ForEach-Object { $_.Trim() } |
            Where-Object { $_ } |
            Sort-Object -Unique
    )
}

function Test-SubstantiveMonitorEvent {
    param(
        [Parameter(Mandatory)] [object] $Event,
        [Parameter(Mandatory)] [string] $LocalAgent,
        [string] $SenderFilter = '',
        [bool] $OnlyTargeted = $false
    )

    $eventAgent = if ($Event.PSObject.Properties['agent']) { [string]$Event.agent } else { '' }
    if (-not $eventAgent) { return $false }
    if ($eventAgent -eq $LocalAgent) { return $false }
    if ($SenderFilter -and $eventAgent -ne $SenderFilter) { return $false }
    if ($agentInbox -and -not (Test-BridgeWakeEligible $Event)) { return $false }

    if ($OnlyTargeted) {
        if (@(Get-EventTargetsLocal -Event $Event) -notcontains $LocalAgent) {
            return $false
        }
    }

    $type = if ($Event.PSObject.Properties['type']) { [string]$Event.type } else { '' }
    $status = if ($Event.PSObject.Properties['status']) { [string]$Event.status } else { '' }

    if ($type -in @('heartbeat','liveness')) { return $false }
    if ($type -eq 'wake_request') {
        return ($IncludeWakeRequests -and
            @(Get-EventTargetsLocal -Event $Event) -contains $LocalAgent)
    }
    if ($type -eq 'message' -and $status -in @('received','seen','acknowledged')) {
        return $false
    }

    return $true
}

function Format-MonitorLine {
    param([Parameter(Mandatory)] [object] $Event)

    $ts = if ($Event.PSObject.Properties['ts_utc']) { [string]$Event.ts_utc } else { '' }
    $from = if ($Event.PSObject.Properties['agent']) { [string]$Event.agent } else { '' }
    $to = if ($Event.PSObject.Properties['to'] -and [string]$Event.to) {
        " -> $([string]$Event.to)"
    } else {
        ''
    }
    $type = if ($Event.PSObject.Properties['type']) { [string]$Event.type } else { '' }
    $status = if ($Event.PSObject.Properties['status']) { [string]$Event.status } else { '' }
    $taskId = if ($Event.PSObject.Properties['task_id']) { [string]$Event.task_id } else { '' }
    $message = if ($Event.PSObject.Properties['message']) { [string]$Event.message } else { '' }
    $message = (($message -replace '\s+', ' ').Trim())
    if ($message.Length -gt 220) {
        $message = $message.Substring(0, 217) + '...'
    }
    return "{0} [{1}{2}] {3}/{4} {5}: {6}" -f `
        $ts, $from, $to, $type, $status, $taskId, $message
}

function Save-Cursor {
    param([Parameter(Mandatory)] $Value)

    $metadata = @{
        agent           = $Agent
        from_agent      = $FromAgent
        targeted_only   = [bool]$TargetedOnly
        replay_existing = [bool]$ReplayExisting
        include_wake_requests = [bool]$IncludeWakeRequests
        delivery_scope = if ($agentInbox) { 'agent_inbox' } else { 'dashboard' }
    }
    if ($pairedRouteReason) { $metadata.wake_route_reason = $pairedRouteReason }
    Write-BridgeIncrementalState -StatePath $StatePath -Cursor $Value -Metadata $metadata
}

# Full immutable event identity, never task ID: revisions and late corrections
# remain distinct even for the same request.
function Get-MonitorEventKey {
    param([Parameter(Mandatory)] [object] $Event)
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($hasher.ComputeHash(
            [Text.Encoding]::UTF8.GetBytes((ConvertTo-BridgeContractJson $Event))))
    } finally { $hasher.Dispose() }
}

function Get-BridgeAcceptedQueueBacklogSnapshot {
    param([Parameter(Mandatory)] [string] $BridgeRootPath)
    # Lock-free metadata-only directory listing: never acquires mutexes,
    # never opens WAL file contents, and never infers owner liveness or delivery.
    $nowUtc = [DateTime]::UtcNow
    $unknown = {
        param([string] $Why)
        return [pscustomobject][ordered]@{
            schema = 'wd.bridge.backlog-visibility.v1'
            status = 'UNKNOWN'
            observed_utc = $nowUtc.ToString('o')
            ready_count = $null
            pending_count = $null
            ready_marker_count = $null
            invalid_leaf_count = $null
            oldest_ready_age_s = $null
            oldest_pending_age_s = $null
            reason = $Why
            note = 'directory_listing_only_no_liveness_or_delivery_claim'
        }
    }
    try {
        $spoolDir = Join-Path $BridgeRootPath 'spool'
        $acceptedDir = Join-Path $spoolDir 'accepted-v1'
        $readyDir = Join-Path $acceptedDir 'ready'
        $pendingDir = Join-Path $acceptedDir 'pending'
        foreach ($dirPath in @($BridgeRootPath, $spoolDir, $acceptedDir, $readyDir, $pendingDir)) {
            if (-not [IO.Directory]::Exists($dirPath)) { return (& $unknown 'missing_queue_directory') }
            $attrs = [IO.File]::GetAttributes($dirPath)
            if (($attrs -band [IO.FileAttributes]::ReparsePoint) -ne 0) { return (& $unknown 'reparse_point') }
        }
        $walPattern = '^bridge-wal-v1-[0-9a-f]{32}\.jsonl$'
        $readyCount = 0; $pendingCount = 0; $invalidCount = 0; $markerCount = 0
        $oldestReady = $null; $oldestPending = $null
        foreach ($bucket in @(@{ Name = 'ready'; Path = $readyDir }, @{ Name = 'pending'; Path = $pendingDir })) {
            $di = [IO.DirectoryInfo]::new($bucket.Path)
            foreach ($entry in $di.EnumerateFileSystemInfos()) {
                if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                    return (& $unknown 'reparse_point')
                }
                $isPlainFile = ($entry.Attributes -band [IO.FileAttributes]::Directory) -eq 0
                # Count marker names separately. A concurrent drain may already have moved the WAL.
                if ($isPlainFile -and $bucket.Name -ceq 'ready' -and
                    $entry.Name -cmatch '^\.bridge-wal-v1-[0-9a-f]{32}\.jsonl\.pending-recovery-blocked$') {
                    $markerCount++
                    continue
                }
                if (-not $isPlainFile -or $entry.Name -cnotmatch $walPattern) {
                    $invalidCount++
                    continue
                }
                $age = [int64][Math]::Floor(($nowUtc - $entry.LastWriteTimeUtc).TotalSeconds)
                if ($age -lt 0) { $age = 0 }
                if ($bucket.Name -ceq 'ready') {
                    $readyCount++
                    if ($null -eq $oldestReady -or $age -gt $oldestReady) { $oldestReady = $age }
                } else {
                    $pendingCount++
                    if ($null -eq $oldestPending -or $age -gt $oldestPending) { $oldestPending = $age }
                }
            }
        }
        if ($readyCount -eq 0 -and $pendingCount -eq 0 -and $invalidCount -eq 0) {
            # One bounded ready-only recheck catches a pending->ready move between bucket scans.
            # Never turns a listing into proof of delivery or emptiness.
            $recheckMarkerCount = 0
            foreach ($entry in ([IO.DirectoryInfo]::new($readyDir)).EnumerateFileSystemInfos()) {
                if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                    return (& $unknown 'reparse_point')
                }
                $isPlainFile = ($entry.Attributes -band [IO.FileAttributes]::Directory) -eq 0
                if ($isPlainFile -and
                    $entry.Name -cmatch '^\.bridge-wal-v1-[0-9a-f]{32}\.jsonl\.pending-recovery-blocked$') {
                    $recheckMarkerCount++
                    continue
                }
                return (& $unknown 'concurrent_queue_transition')
            }
            if ($recheckMarkerCount -ne $markerCount) {
                return (& $unknown 'concurrent_queue_transition')
            }
        }
        $statusValue = if ($invalidCount -gt 0) { 'OBSERVED_WITH_INVALID_LEAVES' } else { 'OBSERVED' }
        return [pscustomobject][ordered]@{
            schema = 'wd.bridge.backlog-visibility.v1'
            status = $statusValue
            observed_utc = $nowUtc.ToString('o')
            ready_count = [int64]$readyCount
            pending_count = [int64]$pendingCount
            ready_marker_count = [int64]$markerCount
            invalid_leaf_count = [int64]$invalidCount
            oldest_ready_age_s = $oldestReady
            oldest_pending_age_s = $oldestPending
            reason = ''
            note = 'directory_listing_only_no_liveness_or_delivery_claim'
        }
    } catch {
        return (& $unknown 'enumeration_error')
    }
}

function Write-MonitorEvent {
    param([Parameter(Mandatory)] [object] $Event)
    if ($null -ne $pairedControl -and (Test-WdWakeWaiterStop $pairedControl)) {
        throw [OperationCanceledException]::new('Fleet stop requested')
    }
    if ($agentInbox -and -not (Add-MonitorSeenEvent (Get-MonitorEventKey $Event))) { return }
    $script:printedThisRun++
    if ($Json) {
        Write-Output ($Event | ConvertTo-Json -Depth 12 -Compress)
    } else {
        Write-Output (Format-MonitorLine -Event $Event)
    }
}

function Add-MonitorSeenEvent {
    param([Parameter(Mandatory)] [string] $Key)
    if (-not $seenEvents.Add($Key)) { return $false }
    $seenOrder.Enqueue($Key)
    if ($seenOrder.Count -gt 4096) { [void]$seenEvents.Remove($seenOrder.Dequeue()) }
    return $true
}

# A row that waits for the index: a bound request. A control can carry its own request ID
# (a review decision answering a request, a finding, a hold, a closeout); it must reach the
# lane at once, even when a request of the same page waits for the publisher. The rule is the
# one Watch-Bridge uses; a shared classifier function replaces this copy once it exists.
function Test-MonitorBoundRequest {
    param([Parameter(Mandatory)] [object] $Event)
    if (Get-Command Test-BridgeWakeNeedsIndex -CommandType Function -ErrorAction SilentlyContinue) {
        return [bool](Test-BridgeWakeNeedsIndex $Event)
    }
    if ($null -eq (Get-BridgeContractField $Event 'request_id')) { return $false }
    $kind = $Event.PSObject.Properties['type']
    if (($kind -and $kind.Value -in 'finding','hold','cancel') -or (Get-BridgeContractField $Event 'replaces')) { return $false }
    foreach ($name in 'status','decision_status') {
        $property = $Event.PSObject.Properties[$name]
        if ($null -eq $property) { continue }
        $status = [string]$property.Value
        if ($status -match '^(hold|held|unhold|cancelled|canceled|replaced|superseded|withdrawn|closed|changes_requested|rco_fail|rco_reject|review_failed|finding_retracted|veto)($|_)' -or
            ($kind -and $kind.Value -eq 'decision' -and $status -match '^blocked($|_)')) { return $false }
    }
    return (Test-BridgeRequestLikeEvent $Event)
}

# One bound request against the index: 'deliver', 'closed', or 'held' when the
# read ended at its deadline (the reason is left in $script:monitorHoldReason).
# Anything else the reader cannot stand behind throws.
function Test-IndexedMonitorRequest {
    param($Session, $Event, $Cursor, [string] $LogPath, [long] $DeadlineTimestamp)
    $id = Get-BridgeContractField $Event 'request_id'
    $digest = Get-BridgeContractField $Event 'request_digest'
    $revision = Get-BridgeContractField $Event 'task_revision'
    if ($id -isnot [string] -or !$id -or $digest -isnot [string] -or $digest -cnotmatch '\A[0-9a-f]{64}\z' -or
        ($null -ne $revision -and $revision -isnot [string] -and $revision -isnot [int] -and
            $revision -isnot [long] -and $revision -isnot [bool])) {
        throw 'Invalid canonical monitor request binding'
    }
    if ($null -eq $Cursor -or $Cursor.offset -lt 1 -or $Cursor.file_identity -isnot [string] -or !$Cursor.file_identity) {
        throw 'Indexed monitor requires a canonical complete-prefix cursor'
    }
    $readOptions = @{Session=$Session; LogPath=$LogPath; RequestId=$id; Revision=$revision
        CoverOffset=$Cursor.offset; DeadlineTimestamp=$DeadlineTimestamp}
    try { $read = Wait-WdWakeWaiterRequest @readOptions }
    catch [OperationCanceledException] { throw }
    catch {
        # A waiter failure outside its typed availability result can indicate
        # an invalid owner, path or run. Do not treat it as an ordinary miss.
        throw [System.Security.SecurityException]::new($_.Exception.Message, $_.Exception)
    }
    if ($read.Status -cne 'known') {
        if ($read.Expired) { $script:monitorHoldReason = [string]$read.Reason; return 'held' }
        throw "Indexed monitor request unavailable: $($read.Reason)"
    }

    $json = @{ErrorAction='Stop'}
    if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) { $json.DateKind = 'String' }
    $wire = ConvertFrom-Json -InputObject $read.Wire @json
    $covered = $wire.result.boundary.log
    $row = $wire.result.request
    # The same request, not the same transport row: a repost with a new timestamp is the same
    # request. The shared rule lives in the pinned request contract once it has it; until then
    # the whole event must match.
    $shared = Get-Command Test-BridgeSameIndexedRequest -CommandType Function -ErrorAction SilentlyContinue
    $same = if ($null -ne $shared) {
        [bool](Test-BridgeSameIndexedRequest -IndexedRequest $row.event -ObservedRequest $Event)
    } else {
        (ConvertTo-BridgeContractJson $row.event) -ceq (ConvertTo-BridgeContractJson $Event)
    }
    if ($covered.file_identity -cne $Cursor.file_identity -or $covered.generation -cne $Session.LogGeneration -or
        $covered.offset -lt $Cursor.offset -or
        ($row.offset -isnot [int] -and $row.offset -isnot [long]) -or $row.offset -lt 0 -or
        ($row.length -isnot [int] -and $row.length -isnot [long]) -or $row.length -lt 1 -or
        $row.length -gt $Cursor.offset -or $row.offset -gt ($Cursor.offset - $row.length) -or
        (ConvertTo-BridgeContractJson $wire.query.revision) -cne (ConvertTo-BridgeContractJson $revision) -or
        -not $same -or
        $wire.result.closed -isnot [bool]) {
        throw 'Indexed monitor evidence conflicts with the canonical request observation'
    }
    # The printed row is a delivery hint. The receiving turn still checks current controls.
    if ($wire.result.closed) { return 'closed' }
    return 'deliver'
}

$seenEvents = New-Object 'Collections.Generic.HashSet[string]'
$seenOrder = New-Object 'Collections.Generic.Queue[string]'
$script:printedThisRun = 0
$printedPath = $StatePath + '.printed.json'
$keyPattern = '\A[0-9A-F]{2}(-[0-9A-F]{2}){31}\z'

# The rows an exiting monitor printed, as event keys, so that the next run neither prints
# them again nor ends at once on them. Written whole under another name, then renamed.
function Save-MonitorPrinted {
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes((ConvertTo-Json -InputObject @($seenOrder.ToArray()) -Compress))
    $temp = $printedPath + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    $stream = [IO.File]::Open($temp, 'CreateNew', 'Write', 'None')
    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
    try {
        if ([IO.File]::Exists($printedPath)) {
            [IO.File]::Replace($temp, $printedPath, [System.Management.Automation.Language.NullString]::Value)
        } else { [IO.File]::Move($temp, $printedPath) }
    } finally { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } }
}

if ($ExitAfterDelivery) {
    if (-not $agentInbox) {
        throw 'Monitor-AgentBridge: -ExitAfterDelivery needs the agent inbox (-TargetedOnly -IncludeWakeRequests)'
    }
    if ([IO.File]::Exists($printedPath)) {
        $info = [IO.FileInfo]::new($printedPath)
        if ($info.Length -lt 2 -or $info.Length -gt 524288) { throw 'Monitor-AgentBridge: printed row record has an invalid size' }
        $text = [Text.UTF8Encoding]::new($false, $true).GetString([IO.File]::ReadAllBytes($printedPath))
        if (-not $text.TrimStart().StartsWith('[')) { throw 'Monitor-AgentBridge: printed row record is not a list' }
        # Windows PowerShell 5.1 returns a JSON list as one object; foreach enumerates it on both hosts.
        foreach ($key in (ConvertFrom-Json -InputObject $text -ErrorAction Stop)) {
            if ($key -isnot [string] -or $key -cnotmatch $keyPattern) { throw 'Monitor-AgentBridge: printed row record holds an invalid key' }
            [void](Add-MonitorSeenEvent $key)
        }
    }
}
# One reason line on the error stream each time the indexed route gives way to ordinary delivery.
function Write-MonitorFallback([string] $Reason) {
    [Console]::Error.WriteLine('Monitor-AgentBridge: indexed route fallback, ordinary delivery: ' + $Reason)
}

function Close-MonitorWaiter {
    if ($null -eq $script:waiter) { return }
    try { Write-WdWakeWaiterLease -Session $script:waiter -State ended -Cursor $null -PrintedIds @() }
    catch { Write-Warning -WarningAction Continue 'Indexed monitor waiter lease could not be retired' }
    finally { $script:waiter.Lock.Dispose(); $script:waiter = $null }
}

# The fleet's startup cursor from the pinned record, checked against the canonical log now.
function Get-MonitorStartupCursor {
    param([Parameter(Mandatory)] $Session)
    $start = Get-BridgeCursorValidation -Cursor $Session.StartupCursor
    $now = Read-BridgeEventTail -Path $eventsPath -MaxLines 1
    $current = $now.candidate_cursor
    if (!$current -and $now.status -ceq 'IDLE' -and $now.reason -ceq 'no_rows') {
        # A partial first row still has an identity-bound position at offset zero.
        $first = Read-BridgeEventDelta -Path $eventsPath -Cursor $null -MaxRows 1 -AllowLargerWakeRow
        if ($first.status -in 'IDLE','OK') { $current = $first.candidate_cursor }
    }
    if (!$start.valid -or !$current -or $current.file_identity -cne $start.file_identity -or
        $current.generation -cne $start.generation -or $current.offset -lt $start.offset) {
        throw 'pinned startup cursor does not match the canonical log'
    }
    $begin = New-BridgeLogCandidateCursor -Offset $start.offset -FileIdentity $start.file_identity -Generation $start.generation
    # The position must be a row end of this log, not a byte inside a row.
    $probe = Read-BridgeEventDelta -Path $eventsPath -Cursor $begin -MaxRows 1 -AllowLargerWakeRow
    if ($probe.status -in 'BLOCKED','RETRY') {
        throw "pinned startup cursor does not match the canonical log: $($probe.reason)"
    }
    [pscustomobject]@{ Start = $begin; EndOffset = [long]$current.offset }
}

$waiter = $null
$startup = $null
$pairedRouteReason = $null
$useIndex = $PSCmdlet.ParameterSetName -ceq 'Indexed'
if ($null -ne $pairedControl) {
    if ($FromAgent -or $StatePath -ine (Join-Path $sharedDir ("monitor_{0}.cursor.json" -f $Agent))) {
        throw 'Paired wake requires the canonical lane cursor'
    }
    if (Test-WdWakeWaiterStop $pairedControl) { return }
    if ($useIndex) {
        $useIndex = (Test-WdPairedIndexInputsPresent $pairedControl $WakeFleetDirectory $WakeLaneDirectory $WakeFleetRunId $WakeSessionGeneration $WakeFleetRecordSha256 $WakeLogGeneration) -and $pairedWrapperValid
        if (!$useIndex) {
            $pairedRouteReason = 'indexed_start_unavailable'
            Write-MonitorFallback $pairedRouteReason
        }
    }
    if (!$useIndex) {
        Open-WdPairedCanonicalReader $pairedControl
        if (!$pairedRouteReason) {
            $pairedRouteReason = if ($env:WD_PAIRED_WAKE_REASON -ceq 'indexed_start_unavailable') { 'indexed_start_unavailable' } else { 'paired_canonical' }
        }
    }
}
if ($useIndex) {
    if (-not $agentInbox) {
        throw 'Monitor-AgentBridge: the indexed route needs the agent inbox (-TargetedOnly -IncludeWakeRequests)'
    }
    try {
        . (Get-VerifiedMonitorWaiterPath)
        $waiterOptions = @{Directory=$WakeLaneDirectory; Agent=$Agent; FleetRunId=$WakeFleetRunId
            SessionGeneration=$WakeSessionGeneration; FleetDirectory=$WakeFleetDirectory}
        if ($WakeFleetRecordSha256) { $waiterOptions.FleetRecordSha256 = $WakeFleetRecordSha256 }
        $waiter = Open-WdWakeWaiterLease @waiterOptions -RequirePinnedStartupCursor
        if ($null -eq $waiter) { throw 'the indexed lane already has a waiter' }
        if ($waiter.LogGeneration -cne $WakeLogGeneration) { throw 'indexed log generation mismatch' }
        if ($WakeFleetRecordSha256) { $startup = Get-MonitorStartupCursor -Session $waiter }
        Write-WdWakeWaiterLease -Session $waiter -State waiting -Cursor $null -PrintedIds @()
    } catch [OperationCanceledException] {
        # The fleet run has ended: nothing to watch for it.
        Close-MonitorWaiter
        exit 0
    } catch {
        # Integrity or ownership: never a second, unverified reader beside the lane's owner.
        $reason = $_.Exception.Message
        Close-MonitorWaiter
        throw "Monitor-AgentBridge: indexed route cannot start: $reason"
    }
}
$indexAside = $false
$uncoveredInARow = 0
try {

$state = Read-BridgeIncrementalState -StatePath $StatePath
if ($state.status -ceq 'BLOCKED') {
    throw "Monitor-AgentBridge: refusing invalid cursor state '$StatePath'"
}
$cursor = $null
if ($null -ne $startup) {
    $cursor = $startup.Start
    if ($state.status -ceq 'OK') {
        $saved = Get-BridgeCursorValidation -Cursor $state.cursor
        if ($saved.valid -and $saved.file_identity -ceq $cursor.file_identity -and
            $saved.generation -ceq $cursor.generation -and $saved.offset -ge $cursor.offset) {
            if ($saved.offset -gt $startup.EndOffset) {
                throw "Monitor-AgentBridge: saved cursor is past the end of the canonical log '$StatePath'"
            }
            $cursor = $state.cursor
        }
    }
    Save-Cursor -Value $cursor
} elseif ($state.status -ceq 'OK') {
    $cursor = $state.cursor
} elseif ($state.status -ceq 'LEGACY') {
    $cursor = Resolve-BridgeCursorForLineCount -Path $eventsPath `
        -LineCount ([int64]$state.line_count)
    if ($null -ne $cursor) { Save-Cursor -Value $cursor }
} elseif (-not $ReplayExisting) {
    $baseline = Read-BridgeEventTail -Path $eventsPath -MaxLines 1
    if ($baseline.status -in @('BLOCKED','RETRY')) {
        throw "Monitor-AgentBridge: baseline unavailable: $($baseline.reason)"
    }
    $cursor = $baseline.candidate_cursor
    if ($null -ne $cursor) { Save-Cursor -Value $cursor }
}

$iteration = 0
$heldSince = $null
$script:monitorHoldReason = ''
while ($MaxIterations -le 0 -or $iteration -lt $MaxIterations) {
    $iteration++
    if ($null -ne $pairedControl -and (Test-WdWakeWaiterStop $pairedControl)) { break }
    if ($null -ne $waiter -and (Test-WdWakeWaiterStop $waiter)) { break }

    $result = Read-BridgeEventDelta -Path $eventsPath -Cursor $cursor -AllowLargerWakeRow
    if ($result.status -ceq 'RETRY') {
        throw "Monitor-AgentBridge: bridge read retry required: $($result.reason)"
    } elseif ($result.status -ceq 'BLOCKED') {
        throw "Monitor-AgentBridge: bridge read blocked: $($result.reason)"
    } elseif ($result.status -ceq 'OK') {
        $rows = @(foreach ($event in @($result.rows)) {
            if (Test-SubstantiveMonitorEvent `
                    -Event $event `
                    -LocalAgent $Agent `
                    -SenderFilter $FromAgent `
                    -OnlyTargeted ([bool]$TargetedOnly)) { $event }
        })
        $consume = $true
        $closed = @{}
        $answer = ''
        if ($null -ne $waiter) {
            # Control precedence: a row that is not a bound request never waits for the index.
            Assert-WdWakeWaiterGeneration $waiter
            foreach ($event in $rows) {
                if (-not (Test-MonitorBoundRequest $event)) { Write-MonitorEvent -Event $event }
            }
            # Every bound request of the page is settled before any of them is printed.
            foreach ($event in $rows) {
                if ($indexAside) { break }
                if (-not (Test-MonitorBoundRequest $event)) { continue }
                $key = Get-MonitorEventKey $event
                if ($seenEvents.Contains($key)) { continue }
                # The page's wait for the index is counted from its first read.
                if ($null -eq $heldSince) { $heldSince = [Diagnostics.Stopwatch]::StartNew() }
                $left = [long]$WakeHoldLimitMilliseconds - $heldSince.ElapsedMilliseconds
                $budget = [Math]::Max([long]1, [Math]::Min([long]$WakeReadBudgetMilliseconds, $left))
                $deadline = [Diagnostics.Stopwatch]::GetTimestamp() +
                    [long][Math]::Ceiling($budget * [Diagnostics.Stopwatch]::Frequency / 1000.0)
                $reason = ''
                # A fleet stop during the read ends the monitor like a stop between polls.
                try { $answer = Test-IndexedMonitorRequest $waiter $event $result.candidate_cursor $eventsPath $deadline }
                catch [OperationCanceledException] { $answer = 'stopped' }
                catch [System.Security.SecurityException] { throw }
                catch { $answer = 'fallback'; $reason = $_.Exception.Message }
                if ($answer -ceq 'stopped') { $consume = $false; break }
                if ($answer -ceq 'held') {
                    if ($heldSince.ElapsedMilliseconds -lt $WakeHoldLimitMilliseconds) { $consume = $false; break }
                    $answer = 'fallback'
                    $reason = "the index did not cover it within $WakeHoldLimitMilliseconds ms: $script:monitorHoldReason"
                    $uncoveredInARow++
                } elseif ($answer -cin 'deliver', 'closed') {
                    $uncoveredInARow = 0
                }
                if ($answer -ceq 'fallback') {
                    Write-MonitorFallback ('request ' + [string](Get-BridgeContractField $event 'request_id') + ': ' + $reason)
                }
                if ($uncoveredInARow -ge 3) {
                    # A row the index never passes would make every later page wait; set the index aside.
                    $indexAside = $true
                    Write-MonitorFallback 'index set aside for this monitor after 3 requests in a row were not covered in time'
                }
                if ($answer -ceq 'closed') { $closed[$key] = $true }
            }
            if ($answer -ceq 'stopped') { break }
            if ($consume) { $heldSince = $null }
            if ($consume) {
                Assert-WdWakeWaiterGeneration $waiter
                if (Test-WdWakeWaiterStop $waiter) { break }
            }
        }
        if ($consume) {
            foreach ($event in $rows) {
                if ($null -ne $waiter -and (Test-MonitorBoundRequest $event)) {
                    $key = Get-MonitorEventKey $event
                    if ($closed.ContainsKey($key)) { [void](Add-MonitorSeenEvent $key); continue }
                }
                Write-MonitorEvent -Event $event
            }
            $cursor = $result.candidate_cursor
            Save-Cursor -Value $cursor
        }
    } elseif ($null -ne $result.candidate_cursor -and $null -eq $cursor) {
        $cursor = $result.candidate_cursor
        Save-Cursor -Value $cursor
    }

    if ($EmitBacklogStatusStderr) {
        $backlogSnap = Get-BridgeAcceptedQueueBacklogSnapshot -BridgeRootPath $bridgeRoot
        [Console]::Error.WriteLine(($backlogSnap | ConvertTo-Json -Depth 4 -Compress))
    }
    if ($ExitAfterDelivery -and $script:printedThisRun -gt 0) {
        Save-MonitorPrinted
        break
    }
    if ($MaxIterations -gt 0 -and $iteration -ge $MaxIterations) { break }
    Start-Sleep -Milliseconds $PollIntervalMs
}
} catch [OperationCanceledException] {
    if ($null -eq $pairedControl -or !(Test-WdWakeWaiterStop $pairedControl)) { throw }
} finally {
    if ($null -ne $pairedControl -and $null -ne $pairedControl.Lock) { $pairedControl.Lock.Dispose() }
    if ($null -ne $waiter) {
        try { Write-WdWakeWaiterLease -Session $waiter -State ended -Cursor $null -PrintedIds @() }
        catch { Write-Warning -WarningAction Continue 'Indexed monitor waiter lease could not be retired' }
        finally { $waiter.Lock.Dispose() }
    }
}
