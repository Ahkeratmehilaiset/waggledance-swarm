#requires -Version 5.1
<#
.SYNOPSIS
    R23.0 bridge wake-on-event watcher.

.DESCRIPTION
    Long-running watcher that polls shared/events.jsonl. When a new
    event arrives whose `to` field targets the watched agent, the
    watcher creates a sentinel file at `<bridgeRoot>/wake_<agent>`.

    The agent's own polling loop should call Test-BridgeWake.ps1 each
    iteration; finding the wake file is a "dirty bit" telling the
    agent there is unread incoming bridge traffic. The wake file is
    consumed (deleted) on read.

    Default cadence is 1 s polling + 250 ms debounce after writing a
    wake file so multiple near-simultaneous events (e.g. Invoke-RoleReview's
    three subprocess emissions) collapse into one wake.

    Per BRIDGE_PROTOCOL: this is push-style, but built on file-poll
    rather than FileSystemWatcher Register-ObjectEvent so it survives
    PowerShell 5.1's job/runspace boundaries cleanly. Background-job
    integration lives in Start-AgentBridgeSession.ps1.

    The indexed waiter option uses the pinned fleet lease and lookup before
    signalling bound requests. One observed page supplies the complete-prefix
    offset and one monotonic read deadline. With a verified lease and cursor,
    an unavailable publication permits a wake hint from the canonical row.

    Toggle: respects $env:WAGGLE_BRIDGE_WAKE_ENABLED. Watcher exits
    immediately if set to '0'.

.PARAMETER Agent
    The agent whose inbox we watch. Wake file is wake_<Agent>.

.PARAMETER PollIntervalMs
    Polling cadence on shared/events.jsonl. Default 1000 ms.

.PARAMETER DebounceMs
    Pause after writing the wake file. Default 250 ms.

.PARAMETER MaxIterations
    Test hook: stop after N polls. 0 means run forever.

.PARAMETER ReadyPath
    Test/diagnostic hook: write a marker after the initial baseline is ready.

.PARAMETER ValidateOnly
    Unpaired indexed preflight hook: verify manifest pins and read-only fleet
    metadata, emit the validation sentinel, and return before any runtime side
    effects.
#>
[CmdletBinding(DefaultParameterSetName='Legacy')]
param(
    [Parameter(Mandatory)]
    [ValidateScript({ $_ -cmatch '^[a-z][a-z0-9_-]{1,32}$' })]
    [string] $Agent,

    [int] $PollIntervalMs = 1000,
    [int] $DebounceMs = 250,
    [int] $MaxIterations = 0,

    # Test/diagnostic hook: force the initial line-count baseline.
    # -1 (default) = auto-detect from the current events.jsonl size, so
    # the watcher fires only on appends made AFTER it starts. >=0 lets
    # the smoke test inject events before the watcher and still observe
    # detection by setting the baseline below those rows.
    [int] $StartLineCount = -1,

    [string] $RuntimeRoot = '',

    [string] $ReadyPath = '',

    [Parameter(Mandatory, ParameterSetName='Indexed')][string] $WakeFleetDirectory,
    [Parameter(Mandatory, ParameterSetName='Indexed')][string] $WakeLaneDirectory,
    [Parameter(Mandatory, ParameterSetName='Indexed')][string] $WakeFleetRunId,
    [Parameter(Mandatory, ParameterSetName='Indexed')][ValidatePattern('^[0-9a-f]{32}$')]
    [string] $WakeLogGeneration,
    [Parameter(Mandatory, ParameterSetName='Indexed')][string] $WakeSessionGeneration,
    [Parameter(ParameterSetName='Indexed')][ValidatePattern('\A[0-9A-Fa-f]{64}\z')][string] $WakeFleetRecordSha256,
    [Parameter(ParameterSetName='Indexed')][ValidateRange(1,10000)]
    [int] $WakeReadBudgetMilliseconds = 8000,
    [switch] $ValidateOnly
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

if ($env:WAGGLE_BRIDGE_WAKE_ENABLED -eq '0') {
    if ($ValidateOnly) { throw 'Indexed wake ValidateOnly is unavailable when WAGGLE_BRIDGE_WAKE_ENABLED=0' }
    Write-Output "Watch-Bridge: disabled via WAGGLE_BRIDGE_WAKE_ENABLED=0; exiting."
    return
}
if ($ValidateOnly) {
    if (![string]::IsNullOrEmpty($env:WD_PAIRED_WAKE_RUN_ID)) {
        throw 'Indexed wake ValidateOnly is not supported for paired wake'
    }
    if ($PSCmdlet.ParameterSetName -cne 'Indexed') {
        throw 'Indexed wake ValidateOnly requires unpaired indexed wake parameters'
    }
    if ([string]::IsNullOrWhiteSpace($WakeSessionGeneration) -or $WakeSessionGeneration.Length -gt 128) {
        throw 'Invalid wake session generation'
    }
}

# Mirror bridge-root resolution from Write-AgentEvent.ps1.
function Get-VerifiedWakeWaiterPath {
    param([switch]$PairedCanonical)
    $anchor = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
    if ($anchor -notmatch '\A[0-9a-f]{64}\z' -or
        [string]$env:WD_BRIDGE_BUNDLE_ROOT -notmatch '\A[A-Za-z]:[\\/]') {
        throw 'Indexed wake requires a launcher bundle and external manifest anchor'
    }
    $bundle = [IO.Path]::GetFullPath($env:WD_BRIDGE_BUNDLE_ROOT).TrimEnd('\')
    if ($PSScriptRoot -ine (Join-Path $bundle 'tools-bootstrap/.agent-bridge/bin') -or
        (!$PairedCanonical -and $env:WD_BRIDGE_PYTHON_WRAPPER -ine (Join-Path $bundle 'Invoke-WdBridgePython.ps1'))) {
        throw 'Indexed wake requires the installed watcher and bridge wrapper'
    }

    $manifestPath = Join-Path $bundle 'deployment-manifest.json'
    $stream = [IO.File]::Open($manifestPath, 'Open', 'Read', 'Read')
    try {
        $size = $stream.Length
        if ($size -lt 1 -or $size -gt 4194304) { throw 'Invalid indexed wake manifest size' }
        $reader = [IO.BinaryReader]::new($stream)
        try { $bytes = $reader.ReadBytes([int]$size) } finally { $reader.Dispose() }
        if ($bytes.Length -ne $size) { throw 'Truncated indexed wake manifest' }
    } finally { $stream.Dispose() }
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $hash = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '') }
    finally { $sha.Dispose() }
    if ($hash -ine $anchor) { throw 'Indexed wake manifest anchor mismatch' }
    $manifest = ([Text.UTF8Encoding]::new($false, $true).GetString($bytes).TrimStart([char]0xFEFF)) | ConvertFrom-Json
    if ($manifest.schema_version -ne 1 -or $manifest.files -isnot [pscustomobject]) {
        throw 'Invalid indexed wake deployment manifest'
    }

    $lease = 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
    foreach ($relative in @('tools-bootstrap/.agent-bridge/bin/Watch-Bridge.ps1',
            $lease, 'tools-bootstrap/tools/wd_wake_guard.ps1', 'Invoke-WdBridgePython.ps1')) {
        if ($PairedCanonical -and $relative -ceq 'Invoke-WdBridgePython.ps1') { continue }
        $pin = $manifest.files.PSObject.Properties[$relative]
        $item = Join-Path $bundle $relative
        if ($null -eq $pin -or $pin.Value -isnot [string] -or
            (Get-FileHash -LiteralPath $item -Algorithm SHA256).Hash -ine $pin.Value) {
            throw "Indexed wake pin mismatch for $relative"
        }
    }
    if ($PairedCanonical) {
        foreach ($name in 'BridgeLogReader','BridgeIncrementalReader','BridgeEventClassifier','BridgeRequestContract','BridgeTelemetry') {
            $relative = "tools-bootstrap/.agent-bridge/bin/$name.ps1"
            $pin = $manifest.files.PSObject.Properties[$relative]
            if ($null -eq $pin -or (Get-FileHash -LiteralPath (Join-Path $bundle $relative)).Hash -ine $pin.Value) {
                throw 'Paired canonical reader pin mismatch'
            }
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

if ($ValidateOnly) {
    . (Get-VerifiedWakeWaiterPath)
    $metaArgs = @{
        Directory = $WakeLaneDirectory
        Agent = $Agent
        FleetRunId = $WakeFleetRunId
        FleetDirectory = $WakeFleetDirectory
        RequirePinnedStartupCursor = $true
        ExpectedLogGeneration = $WakeLogGeneration
    }
    if ($WakeFleetRecordSha256) { $metaArgs.FleetRecordSha256 = $WakeFleetRecordSha256 }
    $meta = Read-WdWakeFleetMetadata @metaArgs
    [pscustomobject]@{
        schema = 'wd.watch-bridge-validate.v1'
        status = 'validated'
        agent = $Agent
        fleet_run_id = $WakeFleetRunId
        log_generation = $meta.LogGeneration
    }
    return
}

$bridgeRoot = if ($RuntimeRoot) {
    $RuntimeRoot
} elseif ($env:AGENT_BRIDGE_RUNTIME_ROOT) {
    [string]$env:AGENT_BRIDGE_RUNTIME_ROOT
} else {
    Split-Path -Parent $PSScriptRoot
}

$pairedControl = $null
if ($env:WD_PAIRED_WAKE_RUN_ID) {
    . (Get-VerifiedWakeWaiterPath -PairedCanonical)
    $pairedControl = Get-WdPairedWakeControl $Agent $bridgeRoot $pairedFleetPin
    [void](Get-WdWakeDirectory (Join-Path $bridgeRoot 'shared'))
    if (Test-WdWakeWaiterStop $pairedControl) { return }
}
if (-not (Test-Path -LiteralPath $bridgeRoot -PathType Container)) {
    [void](New-Item -ItemType Directory -Path $bridgeRoot -Force -ErrorAction Stop)
}

$eventsPath = Join-Path $bridgeRoot 'shared\events.jsonl'
$wakePath = Join-Path $bridgeRoot ("wake_{0}" -f $Agent)
. (Join-Path $PSScriptRoot 'BridgeIncrementalReader.ps1')
. (Join-Path $PSScriptRoot 'BridgeTelemetry.ps1')
. (Join-Path $PSScriptRoot 'BridgeEventClassifier.ps1')
. (Join-Path $PSScriptRoot 'BridgeRequestContract.ps1')

function Test-IsTargeted {
    param(
        [Parameter(Mandatory)] [psobject] $Event,
        [Parameter(Mandatory)] [string] $WatchedAgent
    )

    # Don't wake on our own emissions; the agent already knows what it sent.
    if ($Event.PSObject.Properties.Name -contains 'agent' -and
        $Event.agent -eq $WatchedAgent) {
        return $false
    }

    if (-not ($Event.PSObject.Properties.Name -contains 'to')) {
        return $false
    }

    $to = $Event.to
    if ($null -eq $to -or $to -eq '') { return $false }

    # 'to' is a string; may be single agent or comma-separated list.
    $targets = ($to -split ',') | ForEach-Object { $_.Trim() }
    return ($targets -contains $WatchedAgent -and (Test-BridgeWakeEligible $Event))
}

function Test-WakeNeedsIndex {
    param($Event)
    if ($null -eq (Get-BridgeContractField $Event 'request_id')) { return $false }
    # A control can carry its own request ID. It must reach the lane even when
    # a co-paged request is waiting for the publisher to cover the same bytes.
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

function Test-IndexedWakeRequest {
    param($Session, $Event, $Cursor, [string] $LogPath, [long] $DeadlineTimestamp)
    if ($null -eq $Cursor -or $Cursor.offset -lt 1 -or $Cursor.file_identity -isnot [string] -or !$Cursor.file_identity) {
        throw 'Indexed wake requires a canonical complete-prefix cursor'
    }
    $id = Get-BridgeContractField $Event 'request_id'
    $digest = Get-BridgeContractField $Event 'request_digest'
    $revision = Get-BridgeContractField $Event 'task_revision'
    if ($id -isnot [string] -or !$id -or $digest -isnot [string] -or $digest -cnotmatch '\A[0-9a-f]{64}\z' -or
        ($null -ne $revision -and $revision -isnot [string] -and $revision -isnot [int] -and
            $revision -isnot [long] -and $revision -isnot [bool])) {
        Write-Warning 'Using canonical wake observation: Invalid canonical wake request binding'
        return $true
    }
    $readOptions = @{Session=$Session; LogPath=$LogPath; RequestId=$id; Revision=$revision
        CoverOffset=$Cursor.offset; DeadlineTimestamp=$DeadlineTimestamp}
    $read = Wait-WdWakeWaiterRequest @readOptions
    if ($read.Status -cne 'known') {
        Write-Warning "Using canonical wake observation: $($read.Reason)"
        return $true
    }

    $json = @{ErrorAction='Stop'}
    if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) { $json.DateKind = 'String' }
    # Only an exact, closed request can suppress delivery. Keep lookup evidence
    # validation separate from the waiter, which enforces fleet ownership and stop.
    try {
        $wire = ConvertFrom-Json -InputObject $read.Wire @json
        $covered = $wire.result.boundary.log
        $row = $wire.result.request
        if ($covered.file_identity -isnot [string] -or $covered.file_identity -cne $Cursor.file_identity -or
            $covered.generation -isnot [string] -or $covered.generation -cne $Session.LogGeneration -or
            ($covered.offset -isnot [int] -and $covered.offset -isnot [long]) -or $covered.offset -lt $Cursor.offset -or
            ($row.offset -isnot [int] -and $row.offset -isnot [long]) -or $row.offset -lt 0 -or
            ($row.length -isnot [int] -and $row.length -isnot [long]) -or $row.length -lt 1 -or
            $row.length -gt $Cursor.offset -or $row.offset -gt ($Cursor.offset - $row.length) -or
            (ConvertTo-BridgeContractJson $wire.query.revision) -cne (ConvertTo-BridgeContractJson $revision) -or
            -not (Test-BridgeSameIndexedRequest -IndexedRequest $row.event -ObservedRequest $Event) -or
            $wire.result.closed -isnot [bool]) {
            throw 'Indexed wake evidence conflicts with the canonical request observation'
        }
        return -not $wire.result.closed
    } catch {
        Write-Warning "Using canonical wake observation: $($_.Exception.Message)"
        return $true
    }
}

function Publish-WakeEvents {
    param([object[]]$Events)
    if ($null -ne $pairedControl -and (Test-WdWakeWaiterStop $pairedControl)) {
        throw [OperationCanceledException]::new('Fleet stop requested')
    }
    if ($null -ne $waiter) {
        Assert-WdWakeWaiterGeneration $waiter
        if (Test-WdWakeWaiterStop $waiter) { throw [OperationCanceledException]::new('Fleet stop requested') }
    }
    foreach ($event in $Events) {
        try { Write-BridgeStageObservation -BridgeRoot $bridgeRoot -Stage watcher_seen -Request $event -Target $Agent -Reason $pairedRouteReason }
        catch { Write-Warning ('Watcher latency observation unavailable: ' + $_.Exception.Message) }
    }
    Write-BridgeWakeObservation -Path $wakePath -Events $Events -Reason $pairedRouteReason
}

$waiter = $null
$pairedRouteReason = ''
$useIndex = $PSCmdlet.ParameterSetName -ceq 'Indexed'
if ($null -ne $pairedControl) {
    if (Test-WdWakeWaiterStop $pairedControl) { return }
    if ($useIndex) {
        $useIndex = (Test-WdPairedIndexInputsPresent $pairedControl $WakeFleetDirectory $WakeLaneDirectory $WakeFleetRunId $WakeSessionGeneration $WakeFleetRecordSha256 $WakeLogGeneration) -and $pairedWrapperValid
        if (!$useIndex) {
            $pairedRouteReason = 'indexed_start_unavailable'
            Write-Warning 'Using canonical wake observation: indexed_start_unavailable'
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
    . (Get-VerifiedWakeWaiterPath)
    $waiterOptions = @{Directory=$WakeLaneDirectory; Agent=$Agent; FleetRunId=$WakeFleetRunId
        SessionGeneration=$WakeSessionGeneration; FleetDirectory=$WakeFleetDirectory}
    if ($WakeFleetRecordSha256) { $waiterOptions.FleetRecordSha256 = $WakeFleetRecordSha256 }
    $waiter = Open-WdWakeWaiterLease @waiterOptions -RequirePinnedStartupCursor
    if ($null -eq $waiter) { throw 'Indexed wake lane already has a waiter' }
}
$leaseCursor = $null
try {
    if ($null -ne $waiter) {
        if ($waiter.LogGeneration -cne $WakeLogGeneration) { throw 'Indexed wake log generation mismatch' }
    }
    # Establish a stable identity-bound baseline so replacement cannot masquerade
    # as an append with a coincidentally larger byte length.
    $cursor = $null
    if ($StartLineCount -ge 0) {
        $cursor = Resolve-BridgeCursorForLineCount -Path $eventsPath `
            -LineCount ([int64]$StartLineCount)
    } else {
        $baseline = Read-BridgeEventTail -Path $eventsPath -MaxLines 1
        if ($baseline.status -in @('BLOCKED','RETRY')) {
            throw "Watch-Bridge: baseline unavailable: $($baseline.reason)"
        }
        $cursor = $baseline.candidate_cursor
    }
    if ($useIndex -and $WakeFleetRecordSha256) {
        if (!$cursor -and $StartLineCount -lt 0 -and $baseline.status -ceq 'IDLE' -and $baseline.reason -ceq 'no_rows') {
            # A partial first row still has an identity-bound position at offset zero.
            $first = Read-BridgeEventDelta -Path $eventsPath -Cursor $null -MaxRows 1 -AllowLargerWakeRow
            if ($first.status -in 'IDLE','OK') { $cursor = $first.candidate_cursor }
        }
        $start = Get-BridgeCursorValidation -Cursor $waiter.StartupCursor
        if (!$start.valid -or !$cursor -or $cursor.file_identity -cne $start.file_identity -or
            $cursor.generation -cne $start.generation -or $cursor.offset -lt $start.offset) {
            throw 'Pinned startup cursor does not match the canonical log'
        }
        $offset = $start.offset
        # A restarted waiter resumes its last processed batch within this same session.
        $priorPath = Join-Path $WakeLaneDirectory 'wake-waiter-lease.json'
        if ([IO.File]::Exists($priorPath)) {
            $prior = Read-WdWakeFleetJson $priorPath 65536
            if ($prior.agent -ceq $Agent -and $prior.fleet_run_id -ceq $WakeFleetRunId -and
                $prior.session_generation -ceq $WakeSessionGeneration -and $null -ne $prior.cursor) {
                $saved = Get-BridgeCursorValidation -Cursor $prior.cursor
                if (!$saved.valid -or $saved.file_identity -cne $start.file_identity -or
                    $saved.generation -cne $WakeLogGeneration -or $saved.offset -lt $offset -or $saved.offset -gt $cursor.offset) {
                    throw 'Prior waiter cursor does not match the pinned fleet startup'
                }
                $offset = $saved.offset
            }
        }
        $cursor = New-BridgeLogCandidateCursor -Offset $offset -FileIdentity $start.file_identity -Generation $start.generation
        $leaseCursor = @{offset=$offset; file_identity=$start.file_identity; generation=$WakeLogGeneration}
    }

    if ($null -ne $waiter -and $waiter.AwaitingFirstPublication) {
        # Capture the complete-row position before waiting. A request can arrive
        # during the first build and must still be read from this position.
        if ($null -eq $cursor) {
            if ($StartLineCount -ne 0) { throw 'Indexed wake startup requires a complete log baseline' }
            $stream = Open-BridgeLogReadStream -Path $eventsPath
            try {
                $cursor = New-BridgeLogCandidateCursor -Offset 0 -FileIdentity (Get-BridgeLogFileIdentity $stream)
            } finally { $stream.Dispose() }
        }
        $position = @{offset=$cursor.offset; file_identity=$cursor.file_identity; generation=$waiter.LogGeneration}
        Write-WdWakeWaiterLease -Session $waiter -State waiting -Cursor $position -PrintedIds @()
        if (Test-WdWakeWaiterStop $waiter) { return }
        Assert-WdWakeWaiterGeneration $waiter
        $view = Get-WdWakeIndexView $waiter
        if ($view.Kind -ceq 'ready') {
            $log = $view.Boundary.log
            if ($log.generation -cne $waiter.LogGeneration -or $log.file_identity -cne $cursor.file_identity -or
                $log.prefix_sha256 -cnotmatch '\A[0-9a-f]{64}\z') { throw 'Indexed wake startup boundary mismatch' }
            $stream = Open-BridgeLogReadStream -Path $eventsPath
            try {
                if ((Get-BridgeLogFileIdentity $stream) -cne $cursor.file_identity -or $stream.Length -lt $view.Offset) {
                    throw 'Indexed wake startup log identity or generation changed'
                }
            } finally { $stream.Dispose() }
        } else {
            Write-Warning "Using canonical wake observation: $($view.Reason)"
        }
    } elseif ($null -ne $waiter) {
        Write-WdWakeWaiterLease -Session $waiter -State waiting -Cursor $null -PrintedIds @()
    }

    if ($ReadyPath) {
        Set-Content -LiteralPath $ReadyPath `
            -Value ([datetime]::UtcNow.ToString('o')) `
            -Encoding UTF8 -NoNewline -Force -ErrorAction Stop
    }

    $iteration = 0
    $seenWakeEvents=New-Object 'Collections.Generic.HashSet[string]'
    $seenWakeOrder=New-Object 'Collections.Generic.Queue[string]'
    while ($MaxIterations -le 0 -or $iteration -lt $MaxIterations) {
        $iteration++
        if ($null -ne $pairedControl -and (Test-WdWakeWaiterStop $pairedControl)) { break }
        if ($null -ne $waiter -and (Test-WdWakeWaiterStop $waiter)) { break }
        Start-Sleep -Milliseconds $PollIntervalMs

        $result = Read-BridgeEventDelta -Path $eventsPath -Cursor $cursor -AllowLargerWakeRow
        if ($result.status -ceq 'RETRY') {
            throw "Watch-Bridge: bridge read retry required: $($result.reason)"
        }
        if ($result.status -ceq 'BLOCKED') {
            throw "Watch-Bridge: bridge read blocked: $($result.reason)"
        }
        if ($result.status -ne 'OK') {
            if ($null -eq $cursor -and $null -ne $result.candidate_cursor) {
                $cursor = $result.candidate_cursor
            }
            continue
        }

        $wakeEvents=[Collections.Generic.List[object]]::new()
        $indexedEvents=[Collections.Generic.List[object]]::new()
        foreach ($ev in @($result.rows)) {
            if (Test-IsTargeted -Event $ev -WatchedAgent $Agent) {
                # Dedupe only an identical immutable event, not task IDs or payload
                # similarity. A new revision, late answer or correction still wakes.
                $hasher=[Security.Cryptography.SHA256]::Create()
                try { $eventKey=[BitConverter]::ToString($hasher.ComputeHash([Text.Encoding]::UTF8.GetBytes((ConvertTo-BridgeContractJson $ev)))) }
                finally { $hasher.Dispose() }
                if (-not $seenWakeEvents.Add($eventKey)) { continue }
                $seenWakeOrder.Enqueue($eventKey)
                if ($seenWakeOrder.Count -gt 4096) { [void]$seenWakeEvents.Remove($seenWakeOrder.Dequeue()) }
                if ($null -ne $waiter -and (Test-WakeNeedsIndex $ev)) {
                    $indexedEvents.Add($ev)
                } else { $wakeEvents.Add($ev) }
            }
        }
        $published = $wakeEvents.Count -gt 0
        if ($published) { Publish-WakeEvents $wakeEvents.ToArray() }
        if ($indexedEvents.Count) {
            $wakeEvents.Clear()
            $deadline = [Diagnostics.Stopwatch]::GetTimestamp() +
                [long][Math]::Ceiling($WakeReadBudgetMilliseconds * [Diagnostics.Stopwatch]::Frequency / 1000.0)
            foreach ($ev in $indexedEvents) {
                if (Test-IndexedWakeRequest $waiter $ev $result.candidate_cursor $eventsPath $deadline) {
                    $wakeEvents.Add($ev)
                }
            }
            if ($wakeEvents.Count) {
                Publish-WakeEvents $wakeEvents.ToArray()
                $published = $true
            }
        }
        $cursor = $result.candidate_cursor
        if ($published) { Start-Sleep -Milliseconds $DebounceMs }
        if ($useIndex -and $WakeFleetRecordSha256) {
            $leaseCursor.offset = $cursor.offset
            Write-WdWakeWaiterLease -Session $waiter -State waiting -Cursor $leaseCursor -PrintedIds @()
        }
    }
} catch [OperationCanceledException] {
    if (($null -eq $pairedControl -or !(Test-WdWakeWaiterStop $pairedControl)) -and
        ($null -eq $waiter -or !(Test-WdWakeWaiterStop $waiter))) { throw }
} finally {
    if ($null -ne $pairedControl -and $null -ne $pairedControl.Lock) { $pairedControl.Lock.Dispose() }
    if ($null -ne $waiter) {
        try { if (!$WakeFleetRecordSha256 -or $null -ne $leaseCursor) {
            Write-WdWakeWaiterLease -Session $waiter -State ended -Cursor $leaseCursor -PrintedIds @()
        } }
        catch { Write-Warning -WarningAction Continue 'Indexed wake waiter lease could not be retired' }
        finally { $waiter.Lock.Dispose() }
    }
}
