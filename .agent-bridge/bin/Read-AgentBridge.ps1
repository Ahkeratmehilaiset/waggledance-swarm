#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateScript({ $_ -eq '' -or $_ -cmatch '^[a-z][a-z0-9_-]{1,32}$' })] [string] $Agent = '',
    [int] $Tail = 40,
    # Keep the interactive continuity view responsive on large bridge logs.
    # Use 0 for one paged full snapshot (at most 256 MiB / 100k rows).
    [int] $ContinuityTail = 5000,
    [switch] $OtherOnly,
    [switch] $ShowClaims,
    [switch] $ShowLiveness,
    [switch] $ShowScoreboard,
    [switch] $NoContinuity,
    [switch] $NoAckReceived,
    [switch] $Raw,
    [switch] $Compact,
    [string] $AfterEvent = '',
    [string] $EventId = '',
    [string] $PythonExecutable = 'python',
    [switch] $CanonicalOnly
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

if ($CanonicalOnly) {
    if (-not $Raw -or -not $NoAckReceived) {
        throw '-CanonicalOnly requires both -Raw and -NoAckReceived.'
    }
    if ($Compact -or $ShowClaims -or $ShowLiveness -or $ShowScoreboard -or
        $PSBoundParameters.ContainsKey('ContinuityTail') -or
        ($PSBoundParameters.ContainsKey('NoContinuity') -and -not $NoContinuity)) {
        throw '-CanonicalOnly cannot include compact, continuity or supplemental views.'
    }
    if ($Tail -lt 0 -or $Tail -gt 100000) {
        throw '-CanonicalOnly requires -Tail in 0..100000 (0 requests a bounded snapshot).'
    }
}

# R13: honor AGENT_BRIDGE_RUNTIME_ROOT. If env var is SET, USE IT
# (create root if missing, fail loud on malformed path).
$bridgeRoot = if ($env:AGENT_BRIDGE_RUNTIME_ROOT) {
    [string]$env:AGENT_BRIDGE_RUNTIME_ROOT
} else {
    Split-Path -Parent $PSScriptRoot
}
if ($Compact) {
    foreach ($legacyOption in @('Agent','Tail','OtherOnly','ShowClaims','ShowLiveness','ShowScoreboard','NoContinuity','NoAckReceived','Raw')) {
        if ($PSBoundParameters.ContainsKey($legacyOption)) {
            throw "Compact view does not accept legacy option $legacyOption; it is always read-only. Read next-action/claims separately."
        }
    }
    # Pure read path: deliberately before drain, sweep, ACK and mkdir.
    $compactTool = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) 'tools/bridge_compact_view.py'
    $compactArgs = @('--events', (Join-Path $bridgeRoot 'shared/events.jsonl'), '--tail', $ContinuityTail)
    if ($AfterEvent) { $compactArgs += @('--after', $AfterEvent) }
    if ($EventId) { $compactArgs += @('--event-id', $EventId) }
    # Pinned lane sessions export WD_BRIDGE_PYTHON_WRAPPER (reboot bundle root). It runs
    # the packaged tool under scoped Python isolation and restores the environment.
    $pinnedWrapper = [string]$env:WD_BRIDGE_PYTHON_WRAPPER
    if (-not $PSBoundParameters.ContainsKey('PythonExecutable') -and $pinnedWrapper) {
        if (-not (Test-Path -LiteralPath $pinnedWrapper -PathType Leaf)) {
            throw "pinned bridge python wrapper is missing: $pinnedWrapper"
        }
        & $pinnedWrapper 'tools/bridge_compact_view.py' @compactArgs
        exit $LASTEXITCODE
    }
    & $PythonExecutable $compactTool @compactArgs
    exit $LASTEXITCODE
}
foreach ($compactOption in @('AfterEvent','EventId','PythonExecutable')) {
    if ($PSBoundParameters.ContainsKey($compactOption)) { throw "$compactOption requires -Compact." }
}
if ($CanonicalOnly) {
    # Keep both the success stream and native stdout free of diagnostics.
    $eventsPath = Join-Path (Join-Path $bridgeRoot 'shared') 'events.jsonl'
    if (-not (Test-Path -LiteralPath $eventsPath -PathType Leaf)) {
        throw 'Read-AgentBridge: canonical event log unavailable.'
    }
    . (Join-Path $PSScriptRoot 'BridgeIncrementalReader.ps1')
    $result = if ($Tail -eq 0) {
        Read-BridgeEventSnapshot -Path $eventsPath -MaxBytes 268435456
    } else {
        Read-BridgeEventTail -Path $eventsPath -MaxLines $Tail
    }
    # The snapshot reader reports partial_record even for a zero-byte file.
    # Trust the frozen length only. A nonempty unfinished row still fails closed.
    $emptySnapshot = $Tail -eq 0 -and $result.status -ceq 'IDLE' -and
        $result.reason -ceq 'partial_record' -and $result.snapshot_length -is [long] -and
        $result.snapshot_length -eq 0 -and @($result.rows).Count -eq 0
    if ($result.status -cne 'OK' -and -not $emptySnapshot -and
        -not ($result.status -ceq 'IDLE' -and $result.reason -ceq 'no_rows')) {
        throw "Read-AgentBridge: canonical read unavailable: $($result.reason)"
    }
    $events = @(foreach ($e in $result.rows) {
        if ($OtherOnly -and $Agent -and [string]$e.agent -eq $Agent) { continue }
        $e
    })
    if ($events.Count) {
        # Windows PowerShell can silently stringify a container past depth 12.
        # At depth 13 that first clipped object/array must regain its JSON
        # delimiters. Compare the whole batch so the outer array counts too.
        $json = $events | ConvertTo-Json -Depth 12 -WarningAction SilentlyContinue -WarningVariable depthWarnings -ErrorAction Stop
        $check = $events | ConvertTo-Json -Depth 13 -WarningAction SilentlyContinue -WarningVariable +depthWarnings -ErrorAction Stop
        if ($depthWarnings -or -not [string]::Equals($json, $check, [StringComparison]::Ordinal)) {
            throw 'Read-AgentBridge: canonical JSON exceeds depth 12.'
        }
    } else {
        $json = '[]'
    }
    [Console]::Error.WriteLine('Read-AgentBridge: canonical only. Accepted events may be pending. Freshness unknown.')
    $json
    exit 0
}
if (-not (Test-Path -LiteralPath $bridgeRoot -PathType Container)) {
    [void](New-Item -ItemType Directory -Path $bridgeRoot -Force -ErrorAction Stop)
}
$eventsPath = Join-Path (Join-Path $bridgeRoot 'shared') 'events.jsonl'
. (Join-Path $PSScriptRoot 'BridgeIncrementalReader.ps1')
$classifier = Join-Path $PSScriptRoot 'BridgeEventClassifier.ps1'
. (Join-Path $PSScriptRoot 'BridgeRequestContract.ps1')
. (Join-Path $PSScriptRoot 'BridgeRoster.ps1')
if (Test-Path -LiteralPath $classifier -PathType Leaf) {
    . $classifier
}

# Deliver previously accepted queued rows before evaluating canonical ACK
# state. This helper is confined to accepted-v1 and cannot fall back to the
# historical legacy spool backlog.
$acceptedDrain = Join-Path $PSScriptRoot 'Drain-AcceptedBridgeQueue.ps1'
$acceptedDrainHealthy = $false
if (Test-Path -LiteralPath $acceptedDrain -PathType Leaf) {
    try {
        $acceptedDrainSummary = (& $acceptedDrain `
            -BridgeRoot $bridgeRoot -ReceiptJson -HonorReplayBackoff) |
            ConvertFrom-Json -ErrorAction Stop
        if ([int64]$acceptedDrainSummary.failed -gt 0) {
            throw "accepted-v1 drain failed for $($acceptedDrainSummary.failed) WAL(s)"
        }
        if ([int64]$acceptedDrainSummary.pending_skipped -gt 0) {
            throw (
                'accepted-v1 drain retained {0} pending WAL(s)' -f
                [int64]$acceptedDrainSummary.pending_skipped
            )
        }
        if (
            [string]$acceptedDrainSummary.schema -cne
                'waggledance.bridge.accepted-queue-drain.v1'
        ) {
            throw 'accepted-v1 drain returned an unsupported receipt'
        }
        $acceptedDrainHealthy = $true
    } catch {
        Write-Warning (
            'Read-AgentBridge: accepted-v1 drain retained queued WALs: ' +
            $_.Exception.Message
        )
    }
} else {
    Write-Warning "Read-AgentBridge: accepted-v1 drain helper missing: $acceptedDrain"
}

# R15: opportunistic stale-claim sweep on every read. Cheap (only
# walks the small active-claims dir). The sweep emits its own
# release/stale_lease events that downstream readers see.
$staleSweep = Join-Path $PSScriptRoot 'Invoke-StaleClaimSweep.ps1'
if (Test-Path -LiteralPath $staleSweep -PathType Leaf) {
    try {
        & $staleSweep -Quiet | Out-Null
    } catch {
        # Sweep is best-effort: a sweep failure must NOT prevent
        # the read from showing the rest of the bridge state.
    }
}

function Read-BridgeEventObjects {
    # Internal review fix R1/A1 (2026-05-09): default 5000 was too low.
    # Heartbeat traffic at 60s * 2 agents is about 2880 events/day, so the
    # tail-truncation silently dropped continuity-section events older
    # than ~2 days. 50000 covers about a month; pass -MaxLines 0 for one
    # full snapshot bounded to 256 MiB / 100k rows (64 MiB pages).
    param([Parameter(Mandatory)] [string] $Path, [int] $MaxLines = 50000)
    $items = New-Object System.Collections.Generic.List[object]
    $result = if ($MaxLines -le 0) {
        Read-BridgeEventSnapshot -Path $Path -MaxBytes 268435456
    } else {
        Read-BridgeEventTail -Path $Path -MaxLines $MaxLines
    }
    if ($result.status -in @('BLOCKED','RETRY')) {
        throw "Read-AgentBridge: stable event snapshot unavailable: $($result.reason)"
    }
    foreach ($event in @($result.rows)) {
        [void]$items.Add($event)
    }
    return $items
}

function Read-BridgeContinuityEventObjects {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $AgentName,
        [int] $MaxLines = 5000
    )

    $items = New-Object System.Collections.Generic.List[object]
    $allEvents = @(Read-BridgeEventObjects -Path $Path -MaxLines $MaxLines)

    $selectedIndexes = New-Object 'System.Collections.Generic.HashSet[int]'
    for ($i = 0; $i -lt $allEvents.Count; $i++) {
        $event = $allEvents[$i]
        $eventType = if ($event.PSObject.Properties['type']) {
            [string]$event.type
        } else { '' }
        if ($eventType -in @('heartbeat','liveness')) {
            continue
        }
        $isAddressedToAgent = Test-BridgeAddressedTo -Event $event `
            -TargetAgent $AgentName
        $eventAgent = if ($event.PSObject.Properties['agent']) {
            [string]$event.agent
        } else { '' }
        $isOwnRequestLike = (
            $eventAgent -eq $AgentName -and
            (Test-BridgeRequestLikeEvent -Event $event)
        )
        if (-not $isAddressedToAgent -and -not $isOwnRequestLike) {
            continue
        }
        [void]$selectedIndexes.Add($i)
        [void]$items.Add($event)
    }

    $taskIds = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::Ordinal
    )
    foreach ($event in $items) {
        $taskId = [string]$event.task_id
        if ($taskId -and
            (Test-BridgeRequestLikeEvent -Event $event) -and
            ((Test-BridgeAddressedTo -Event $event -TargetAgent $AgentName) -or
                [string]$event.agent -eq $AgentName)) {
            [void]$taskIds.Add($taskId)
        }
    }

    if ($taskIds.Count -gt 0) {
        for ($i = 0; $i -lt $allEvents.Count; $i++) {
            if ($selectedIndexes.Contains($i)) { continue }
            $event = $allEvents[$i]
            $eventTaskId = if ($event.PSObject.Properties['task_id']) {
                [string]$event.task_id
            } else { '' }
            if (-not $eventTaskId -or -not $taskIds.Contains($eventTaskId)) {
                continue
            }
            [void]$selectedIndexes.Add($i)
            [void]$items.Add($event)
        }
    }

    # Preserve canonical append order; timestamps are not log positions.
    return @($selectedIndexes | Sort-Object | ForEach-Object { $allEvents[$_] })
}

function Send-ReceivedAck {
    param(
        [Parameter(Mandatory)] [string] $AgentName,
        [Parameter(Mandatory)] [object] $RequestEvent,
        [Parameter(Mandatory)] [System.Collections.Generic.List[object]] $AllEvents
    )

    $taskId = [string]$RequestEvent.task_id
    $requestTs = [string]$RequestEvent.ts_utc
    if (-not $taskId -or -not $requestTs) { return 'not_applicable' }

    $alreadyAcked = @(
        $AllEvents |
            Where-Object {
                [string]$_.agent -eq $AgentName -and
                [string]$_.task_id -eq $taskId -and
                [string]$_.type -eq 'message' -and
                [string]$_.status -eq 'received' -and
                $_.PSObject.Properties['payload'] -and
                $_.payload.PSObject.Properties['request_ts_utc'] -and
                [string]$_.payload.request_ts_utc -eq $requestTs
            } |
            Select-Object -First 1
    )
    if ($alreadyAcked.Count -gt 0) { return 'existing' }
    if (-not $acceptedDrainHealthy) { return 'drain_unhealthy' }

    $payloadJson = ([ordered]@{
        request_ts_utc = $requestTs
        request_agent  = [string]$RequestEvent.agent
        request_type   = [string]$RequestEvent.type
        request_status = [string]$RequestEvent.status
    } | ConvertTo-Json -Depth 6 -Compress)

    $message = "received {0}/{1} from {2}" -f `
        [string]$RequestEvent.type, [string]$RequestEvent.status, [string]$RequestEvent.agent
    $bindingArgs = @{}
    if (Get-BridgeContractField $RequestEvent 'request_id') {
        $bindingArgs['ReplyToEventJson'] = $RequestEvent | ConvertTo-Json -Depth 32 -Compress
    }

    $ackOutput = @(
        & (Join-Path $PSScriptRoot 'Write-AgentEvent.ps1') `
            -Agent $AgentName `
            -To ([string]$RequestEvent.agent) `
            -Type message `
            -Status received `
            -TaskId $taskId `
            -Message $message `
            -PayloadJson $payloadJson @bindingArgs
    )
    $ackEvents = @($ackOutput | Where-Object {
        $_ -is [psobject] -and
        [string]$_.task_id -ceq $taskId -and
        [string]$_.status -ceq 'received'
    })
    if ($ackEvents.Count -ne 1) {
        throw "received ACK writer returned no unique event for task $taskId"
    }
    $deliveryProperty = $ackEvents[0].PSObject.Properties['_bridge_delivery']
    if ($null -eq $deliveryProperty -or $null -eq $deliveryProperty.Value) {
        throw "received ACK writer returned no delivery receipt for task $taskId"
    }
    $delivery = $deliveryProperty.Value
    if (
        [string]$delivery.delivery_status -ceq 'canonical' -and
        $delivery.canonical_durable -is [bool] -and
        $delivery.canonical_durable -eq $true
    ) {
        return 'canonical'
    }
    if ([string]$delivery.delivery_status -ceq 'queued') {
        return 'queued'
    }
    throw "received ACK returned unsupported delivery status for task $taskId"
}

function Get-BridgeEventTimestampSafe {
    # Internal review fix R4 (2026-05-09): bare [DateTime]::Parse on an
    # empty or malformed ts_utc crashes the whole reader. This wrapper
    # Returns $null on any parse failure so callers can fall back to
    # "no event" handling instead of an unhandled exception.
    param([object] $TsUtc)
    if ($null -eq $TsUtc) { return $null }
    if ($TsUtc -is [DateTime]) {
        return $TsUtc.ToUniversalTime()
    }
    $text = [string]$TsUtc
    if (-not $text) { return $null }
    try {
        return [DateTime]::Parse(
            $text,
            [System.Globalization.CultureInfo]::InvariantCulture,
            [System.Globalization.DateTimeStyles]::AssumeUniversal -bor
                [System.Globalization.DateTimeStyles]::AdjustToUniversal
        ).ToUniversalTime()
    } catch {
        return $null
    }
}

if ($ShowClaims) {
    $claimsDir = Join-Path (Join-Path $bridgeRoot 'work_queue') 'claims'
    Write-Host 'ACTIVE CLAIMS' -ForegroundColor Cyan
    if (Test-Path -LiteralPath $claimsDir) {
        $claims = @(Get-ChildItem -Path $claimsDir -Filter '*.json' -File | Sort-Object LastWriteTime)
        if ($claims.Count -eq 0) {
            Write-Host '  (none)'
        } else {
            foreach ($c in $claims) {
                try {
                    $obj = Get-Content -Raw -Path $c.FullName -Encoding UTF8 | ConvertFrom-Json
                    Write-Host ("  {0} [{1}] by {2}: {3}" -f $obj.task_id, $obj.mode, $obj.agent, $obj.summary)
                    if ($obj.PSObject.Properties['role'] -and [string]$obj.role) {
                        Write-Host ("    role: {0}" -f [string]$obj.role)
                    }
                    if ($obj.PSObject.Properties['agent_uuid'] -and [string]$obj.agent_uuid) {
                        Write-Host ("    agent_uuid: {0}" -f [string]$obj.agent_uuid)
                    }
                    if ($obj.PSObject.Properties['claim_lease_expires_utc'] -and [string]$obj.claim_lease_expires_utc) {
                        Write-Host ("    lease_expires: {0}" -f [string]$obj.claim_lease_expires_utc)
                    }
                    if ($obj.write_scope -and @($obj.write_scope).Count -gt 0) {
                        Write-Host ("    scope: {0}" -f ((@($obj.write_scope)) -join ', '))
                    }
                } catch {
                    Write-Host ("  unreadable claim: {0}" -f $c.Name) -ForegroundColor Yellow
                }
            }
        }
    } else {
        Write-Host '  (none)'
    }
    Write-Host ''
}

if ($Agent -and -not $NoContinuity) {
    Write-Host ("CONTINUITY FOR {0}" -f $Agent) -ForegroundColor Cyan
    if (-not (Test-Path -LiteralPath $eventsPath)) {
        Write-Host '  (no events.jsonl yet)'
        Write-Host ''
    } else {
        $allEvents = @(Read-BridgeContinuityEventObjects -Path $eventsPath -AgentName $Agent -MaxLines $ContinuityTail)
        $requestIndex = New-BridgeRequestIndex $allEvents
        $displayEvents = @(Read-BridgeEventObjects -Path $eventsPath -MaxLines $Tail)
        $displayTaskIds = @{}
        foreach ($displayEvent in $displayEvents) {
            $displayTaskId = [string]$displayEvent.task_id
            if ($displayTaskId) {
                $displayTaskIds[$displayTaskId] = $true
            }
        }
        $requests = @(
            $allEvents |
                Where-Object {
                    (Test-BridgeRequestLikeEvent -Event $_) -and
                    (Test-BridgeAddressedTo -Event $_ -TargetAgent $Agent) -and
                    [string]$_.agent -ne $Agent -and
                    [string]$_.task_id
                }
        )

        if ($requests.Count -eq 0) {
            Write-Host '  incoming: (none)'
        } else {
            Write-Host '  incoming:'
            $latestByTask = [System.Collections.Generic.Dictionary[string,object]]::new([StringComparer]::Ordinal)
            foreach ($r in $requests) {
                Set-BridgeRequestViewEntry $latestByTask (Get-BridgeRequestViewKey $r $Agent) $r
            }
            $receivedByTask = @{}
            $hiddenResolvedCount = 0
            $replyByTask = @{}
            $closureByTask = @{}
            foreach ($eventTaskId in $latestByTask.Keys) {
                $requestForTask = $latestByTask[$eventTaskId]
                $ambiguous = Test-BridgeAmbiguousLegacy $requestIndex $requestForTask
                foreach ($event in $requestIndex.by_task[[string]$requestForTask.task_id]) {
                if ((Test-BridgeAnswerEvent -Event $event) -and (Test-BridgeReplyBinding $requestForTask $event $Agent -AmbiguousLegacy $ambiguous -RequestPosition $requestIndex.positions[$requestForTask] -ReplyPosition $requestIndex.positions[$event])) {
                    $replyByTask[$eventTaskId] = $event
                    continue
                }
                if ((Test-BridgeRequesterClosureEvent -Event $event) -and (Test-BridgeReplyBinding $requestForTask $event $Agent -RequesterClosure $true -AmbiguousLegacy $ambiguous -RequestPosition $requestIndex.positions[$requestForTask] -ReplyPosition $requestIndex.positions[$event])) {
                    $closureByTask[$eventTaskId] = $event
                }
                }
            }
            if (-not $NoAckReceived -and -not $Raw) {
                foreach ($taskId in $latestByTask.Keys) {
                    $receivedByTask[$taskId] = Send-ReceivedAck `
                        -AgentName $Agent `
                        -RequestEvent $latestByTask[$taskId] `
                        -AllEvents $allEvents
                }
            }
            foreach ($taskId in ($latestByTask.Keys | Sort-Object)) {
                $req = $latestByTask[$taskId]
                $reply = @()
                if ($replyByTask.ContainsKey($taskId)) {
                    $reply = @($replyByTask[$taskId])
                }
                if ($reply.Count -gt 0) {
                    $last = $reply[-1]
                    if ($displayTaskIds.ContainsKey([string]$req.task_id)) {
                        Write-Host ("  answered {0}: request {1}/{2} -> {3}/{4}" -f `
                            $req.task_id, $req.type, $req.status, $last.type, $last.status)
                    } else {
                        $hiddenResolvedCount++
                    }
                } else {
                    $closure = @()
                    if ($closureByTask.ContainsKey($taskId)) {
                        $closure = @($closureByTask[$taskId])
                    }
                    if ($closure.Count -gt 0) {
                        $last = $closure[-1]
                        if ($displayTaskIds.ContainsKey([string]$req.task_id)) {
                            Write-Host ("  closed-by-requester {0}: request {1}/{2} -> {3}/{4}" -f `
                                $req.task_id, $req.type, $req.status, $last.type, $last.status)
                        } else {
                            $hiddenResolvedCount++
                        }
                        continue
                    }
                    $receivedSuffix = ''
                    if ($receivedByTask.ContainsKey($taskId)) {
                        $receivedSuffix = switch ([string]$receivedByTask[$taskId]) {
                            'existing' { ' (received)' }
                            'canonical' { ' (received)' }
                            'queued' { ' (ack queued)' }
                            'drain_unhealthy' { ' (ack deferred)' }
                            default { '' }
                        }
                    }
                    Write-Host ("  OPEN {0}{1}: {2}/{3} from {4}: {5}" -f `
                        $req.task_id, $receivedSuffix, $req.type, $req.status, $req.agent, $req.message) `
                        -ForegroundColor Yellow
                }
            }
            if ($hiddenResolvedCount -gt 0) {
                Write-Host ("  ({0} answered/closed item(s) outside -Tail hidden)" -f $hiddenResolvedCount)
            }
        }

        $sentRequests = New-Object System.Collections.Generic.List[object]
        foreach ($r in @($allEvents | Where-Object {
                    [string]$_.agent -eq $Agent -and
                    (Test-BridgeRequestLikeEvent -Event $_)
                } | Sort-Object ts_utc)) {
            foreach ($target in @(Get-BridgeEventTargets -Event $r)) {
                if ($target -and $target -ne $Agent) {
                    [void]$sentRequests.Add([pscustomobject]@{
                        target = $target
                        event = $r
                    })
                }
            }
        }
        if ($sentRequests.Count -eq 0) {
            Write-Host '  outgoing: (none)'
        } else {
            Write-Host '  outgoing:'
            $sentLatestByTask = [System.Collections.Generic.Dictionary[string,object]]::new([StringComparer]::Ordinal)
            foreach ($r in $sentRequests) {
                $sentKey = Get-BridgeRequestViewKey $r.event $r.target
                if ((Get-BridgeContractField $r.event 'request_id') -and $sentLatestByTask.ContainsKey($sentKey)) {
                    if ((Get-BridgeRequestContent $sentLatestByTask[$sentKey].event) -cne (Get-BridgeRequestContent $r.event) -or
                        (Get-BridgeContractField $sentLatestByTask[$sentKey].event 'request_digest') -cne (Get-BridgeContractField $r.event 'request_digest')) {
                        $sentLatestByTask[$sentKey].event | Add-Member -Force NoteProperty request_binding_conflict $true
                    }
                } else { $sentLatestByTask[$sentKey] = $r }
            }
            $sentKeysByTask = @{}
            foreach ($sentKey in $sentLatestByTask.Keys) {
                $sentTaskId = [string]$sentLatestByTask[$sentKey].event.task_id
                if (-not $sentKeysByTask.ContainsKey($sentTaskId)) {
                    $sentKeysByTask[$sentTaskId] = New-Object System.Collections.Generic.List[string]
                }
                [void]$sentKeysByTask[$sentTaskId].Add([string]$sentKey)
            }
            $sentReplyByKey = @{}
            $sentClosureByKey = @{}
            $sentReceivedByKey = @{}
            foreach ($event in $allEvents) {
                $eventTaskId = [string]$event.task_id
                if (-not $eventTaskId -or -not $sentKeysByTask.ContainsKey($eventTaskId)) {
                    continue
                }
                foreach ($sentKey in @($sentKeysByTask[$eventTaskId])) {
                    $reqInfoForKey = $sentLatestByTask[$sentKey]
                    $requestForKey = $reqInfoForKey.event
                    $targetForKey = [string]$reqInfoForKey.target
                    $ambiguous = Test-BridgeAmbiguousLegacy $requestIndex $requestForKey
                    if ((Test-BridgeAnswerEvent -Event $event) -and (Test-BridgeReplyBinding $requestForKey $event $targetForKey -AmbiguousLegacy $ambiguous -RequestPosition $requestIndex.positions[$requestForKey] -ReplyPosition $requestIndex.positions[$event])) {
                        $sentReplyByKey[$sentKey] = $event
                        continue
                    }
                    if ((Test-BridgeRequesterClosureEvent -Event $event) -and (Test-BridgeReplyBinding $requestForKey $event $targetForKey -RequesterClosure $true -AmbiguousLegacy $ambiguous -RequestPosition $requestIndex.positions[$requestForKey] -ReplyPosition $requestIndex.positions[$event])) {
                        $sentClosureByKey[$sentKey] = $event
                        continue
                    }
                    if ([string]$event.agent -eq $targetForKey -and
                        [string]$event.type -eq 'message' -and
                        [string]$event.status -eq 'received' -and
                        (Test-BridgeReplyBinding $requestForKey $event $targetForKey -AmbiguousLegacy $ambiguous -RequestPosition $requestIndex.positions[$requestForKey] -ReplyPosition $requestIndex.positions[$event])) {
                        $sentReceivedByKey[$sentKey] = $event
                    }
                }
            }
            $sentHiddenResolvedCount = 0
            foreach ($taskId in ($sentLatestByTask.Keys | Sort-Object)) {
                $reqInfo = $sentLatestByTask[$taskId]
                $req = $reqInfo.event
                $target = [string]$reqInfo.target
                $reply = @()
                if ($sentReplyByKey.ContainsKey($taskId)) {
                    $reply = @($sentReplyByKey[$taskId])
                }
                if ($reply.Count -gt 0) {
                    $last = $reply[-1]
                    if ($displayTaskIds.ContainsKey([string]$req.task_id)) {
                        Write-Host ("  answered-by-{0} {1}: request {2}/{3} -> {4}/{5}" -f `
                            $target, $req.task_id, $req.type, $req.status, $last.type, $last.status)
                    } else {
                        $sentHiddenResolvedCount++
                    }
                } else {
                    $closure = @()
                    if ($sentClosureByKey.ContainsKey($taskId)) {
                        $closure = @($sentClosureByKey[$taskId])
                    }
                    if ($closure.Count -gt 0) {
                        $last = $closure[-1]
                        if ($displayTaskIds.ContainsKey([string]$req.task_id)) {
                            Write-Host ("  closed-by-{0} {1}: request {2}/{3} -> {4}/{5}" -f `
                                $Agent, $req.task_id, $req.type, $req.status, $last.type, $last.status)
                        } else {
                            $sentHiddenResolvedCount++
                        }
                        continue
                    }
                    $received = @()
                    if ($sentReceivedByKey.ContainsKey($taskId)) {
                        $received = @($sentReceivedByKey[$taskId])
                    }
                    if ($received.Count -gt 0) {
                        Write-Host ("  RECEIVED-BY-{0} {1}: waiting for answer to {2}/{3}: {4}" -f `
                            $target, $req.task_id, $req.type, $req.status, $req.message) `
                            -ForegroundColor Yellow
                    } else {
                        Write-Host ("  WAITING-FOR-{0} {1}: {2}/{3}: {4}" -f `
                            $target, $req.task_id, $req.type, $req.status, $req.message) `
                            -ForegroundColor Yellow
                    }
                }
            }
            if ($sentHiddenResolvedCount -gt 0) {
                Write-Host ("  ({0} answered/closed item(s) outside -Tail hidden)" -f $sentHiddenResolvedCount)
            }
        }
        Write-Host ''
    }
}

if ($ShowLiveness -and -not $NoContinuity) {
    Write-Host 'AGENT LIVENESS' -ForegroundColor Cyan
    if (Test-Path -LiteralPath $eventsPath) {
        $latest = @{}
        $allLivenessEvents = New-Object System.Collections.Generic.List[object]
        $wakeRequests = New-Object System.Collections.Generic.List[object]
        $opens = New-Object System.Collections.Generic.List[object]
        $allLines = @(Read-BridgeEventObjects -Path $eventsPath -MaxLines 0)
        $livenessIndex = New-BridgeRequestIndex $allLines
        foreach ($e in $allLines) {
            [void]$allLivenessEvents.Add($e)
            if ($e.type -eq 'liveness' -or $e.type -eq 'heartbeat') {
                $key = "{0}/{1}" -f $e.agent, $e.type
                $latest[$key] = $e
            }
            if ($e.type -eq 'wake_request' -and $e.status -ne 'closed') {
                $wakeRequests.Add($e) | Out-Null
            }
        }
        $activityTypes = @(
            'liveness','heartbeat','message','done','finding','test',
            'decision','handoff','blocked','claim','release'
        )
        foreach ($wake in $wakeRequests) {
            $target = [string]$wake.to
            $wakeTs = [string]$wake.ts_utc
            if (Test-BridgeBoundRequest $wake) {
                $pendingTargets = @()
                foreach ($recipient in @(Get-BridgeEventTargets $wake)) {
                    $matched = @($allLivenessEvents | Where-Object {
                        (Test-BridgeAnswerEvent $_) -and (Test-BridgeReplyBinding $wake $_ $recipient -RequestPosition $livenessIndex.positions[$wake] -ReplyPosition $livenessIndex.positions[$_])
                    })
                    if (-not $matched.Count) { $pendingTargets += $recipient }
                }
                if ($pendingTargets.Count) { [void]$opens.Add($wake) }
                continue
            }
            $closed = @(
                $allLivenessEvents |
                    Where-Object {
                        [string]$_.task_id -eq [string]$wake.task_id -and
                        [string]$_.type -eq 'wake_request' -and
                        [string]$_.status -eq 'closed' -and
                        [string]$_.ts_utc -gt $wakeTs
                    } |
                    Select-Object -First 1
            )
            $targetActivity = @()
            if ($target) {
                $targetActivity = @(
                    $allLivenessEvents |
                        Where-Object {
                            [string]$_.agent -eq $target -and
                            [string]$_.ts_utc -gt $wakeTs -and
                            $activityTypes -contains [string]$_.type
                        } |
                        Select-Object -First 1
                )
            }
            if ($closed.Count -eq 0 -and $targetActivity.Count -eq 0) {
                $opens.Add($wake) | Out-Null
            }
        }
        $now = (Get-Date).ToUniversalTime()
        # Internal review fix A5 (2026-05-09): hardcoded @('claude','codex')
        # meant any new bridge participant (gpt, operator, system, future
        # peers) was invisible in the liveness section even when they were
        # actively heart-beating. Derive the list from observed
        # liveness/heartbeat keys; fall back to claude+codex when empty so
        # an empty bridge still prints the canonical pair.
        $observedAgents = @(
            $latest.Keys |
                ForEach-Object { ($_ -split '/')[0] } |
                Where-Object { $_ } |
                Sort-Object -Unique
        )
        if ($observedAgents.Count -eq 0) {
            $observedAgents = @('claude','codex')
        }
        foreach ($agent in $observedAgents) {
            $workerClass = Get-BridgeWorkerClass $agent
            if ($workerClass -ne 'active') {
                Write-Host ("  {0}: {1}; not a continuously running fleet worker" -f $agent, $workerClass)
                continue
            }
            foreach ($k in @('liveness','heartbeat')) {
                $key = "{0}/{1}" -f $agent, $k
                if ($latest.ContainsKey($key)) {
                    $e = $latest[$key]
                    $ts = Get-BridgeEventTimestampSafe -TsUtc $e.ts_utc
                    if ($null -eq $ts) {
                        Write-Host ("  {0,-7} {1,-10} malformed timestamp: {2}/{3}" -f `
                            $agent, $k, $e.type, $e.status) -ForegroundColor Yellow
                    } else {
                        $age = ($now - $ts).TotalSeconds
                        $stale = if ($age -gt 300) { ' (STALE)' } else { '' }
                        Write-Host ("  {0,-7} {1,-10} {2}s ago{3}: {4}/{5}" -f `
                            $agent, $k, [int]$age, $stale, $e.type, $e.status)
                    }
                } else {
                    Write-Host ("  {0,-7} {1,-10} (no event)" -f $agent, $k)
                }
            }
        }
        Write-Host ''
        Write-Host 'OPEN WAKE_REQUESTS' -ForegroundColor Cyan
        if ($opens.Count -eq 0) {
            Write-Host '  (none)'
        } else {
            foreach ($e in $opens) {
                Write-Host ("  {0} [{1} -> {2}] sev={3}: {4}" -f `
                    $e.ts_utc, $e.agent, $e.to, $e.severity, $e.message)
            }
        }
        Write-Host ''
    } else {
        Write-Host '  (no events.jsonl yet)'
        Write-Host ''
    }
}

if ($ShowScoreboard) {
    # Internal review additive (2026-05-09): real-time attribution view —
    # who has done what, and how much, since the bridge started. Counts
    # the durable bridge-event types per agent so both Claude and Codex
    # (and the operator) can see at a glance how the iteration loop has
    # shared the load. No filtering by date here; for a windowed view
    # add a later -SinceUtc parameter.
    Write-Host 'AGENT SCOREBOARD' -ForegroundColor Cyan
    if (-not (Test-Path -LiteralPath $eventsPath)) {
        Write-Host '  (no events.jsonl yet)'
        Write-Host ''
    } else {
        $allScoreEvents = Read-BridgeEventObjects -Path $eventsPath -MaxLines 0
        $byAgent = @{}
        foreach ($e in $allScoreEvents) {
            $a = [string]$e.agent
            if (-not $a) { continue }
            if (-not $byAgent.ContainsKey($a)) {
                $byAgent[$a] = [ordered]@{
                    findings_raised  = 0
                    fixes_done       = 0
                    decisions        = 0
                    handoffs         = 0
                    claims           = 0
                    releases         = 0
                    messages_sent    = 0
                    blocked_raised   = 0
                    last_activity    = ''
                    last_message     = ''
                    last_task_id     = ''
                }
            }
            $row = $byAgent[$a]
            switch ([string]$e.type) {
                'finding'  { $row.findings_raised++ }
                'done'     { $row.fixes_done++ }
                'decision' { $row.decisions++ }
                'handoff'  { $row.handoffs++ }
                'claim'    { $row.claims++ }
                'release'  { $row.releases++ }
                'blocked'  { $row.blocked_raised++ }
                'message'  {
                    if ([string]$e.status -ne 'received') { $row.messages_sent++ }
                }
                default    { }
            }
            $tsRaw = [string]$e.ts_utc
            if ($tsRaw -and $tsRaw -gt [string]$row.last_activity) {
                $row.last_activity = $tsRaw
                $row.last_message  = [string]$e.message
                $row.last_task_id  = [string]$e.task_id
            }
        }
        if ($byAgent.Keys.Count -eq 0) {
            Write-Host '  (no agents)'
        } else {
            Write-Host ('  {0,-9} {1,7} {2,5} {3,5} {4,5} {5,5} {6,5} {7,5} {8,5}  last' -f `
                'agent','findings','fixes','decis','hand','claim','rel','msgs','blk')
            foreach ($a in ($byAgent.Keys | Sort-Object)) {
                $row = $byAgent[$a]
                $lastTask = $row.last_task_id
                if (-not $lastTask) { $lastTask = '-' }
                $lastMsg = $row.last_message
                if (-not $lastMsg) { $lastMsg = '-' }
                if ($lastMsg.Length -gt 60) { $lastMsg = $lastMsg.Substring(0,57) + '...' }
                Write-Host ('  {0,-9} {1,7} {2,5} {3,5} {4,5} {5,5} {6,5} {7,5} {8,5}  [{9}] {10}' -f `
                    $a, $row.findings_raised, $row.fixes_done, $row.decisions,
                    $row.handoffs, $row.claims, $row.releases, $row.messages_sent,
                    $row.blocked_raised, $lastTask, $lastMsg)
            }
            # Recent done/finding events — what got fixed, by whom.
            Write-Host ''
            Write-Host '  RECENT FIXES (done + finding/closed)' -ForegroundColor DarkCyan
            $recentFixes = @(
                $allScoreEvents |
                    Where-Object {
                        ([string]$_.type -eq 'done') -or
                        ([string]$_.type -eq 'finding' -and [string]$_.status -eq 'closed')
                    } |
                    Sort-Object ts_utc |
                    Select-Object -Last 12
            )
            if ($recentFixes.Count -eq 0) {
                Write-Host '    (none yet)'
            } else {
                foreach ($f in $recentFixes) {
                    $msg = [string]$f.message
                    if ($msg.Length -gt 70) { $msg = $msg.Substring(0,67) + '...' }
                    Write-Host ('    {0}  {1,-7} {2}/{3} [{4}] {5}' -f `
                        ([string]$f.ts_utc), [string]$f.agent, [string]$f.type,
                        [string]$f.status, [string]$f.task_id, $msg)
                }
            }
        }
        Write-Host ''
    }
}

Write-Host 'RECENT EVENTS' -ForegroundColor Cyan
if (-not (Test-Path -LiteralPath $eventsPath)) {
    Write-Host '  (none)'
    exit 0
}

$events = New-Object System.Collections.Generic.List[object]
foreach ($e in @(Read-BridgeEventObjects -Path $eventsPath -MaxLines $Tail)) {
    if ($OtherOnly -and $Agent -and [string]$e.agent -eq $Agent) { continue }
    [void]$events.Add($e)
}

if ($Raw) {
    $events | ConvertTo-Json -Depth 12
    exit 0
}

foreach ($e in $events) {
    $scope = ''
    if ($e.PSObject.Properties['write_scope'] -and @($e.write_scope).Count -gt 0) {
        $scope = ' scope=' + ((@($e.write_scope)) -join ',')
    }
    $role = ''
    if ($e.PSObject.Properties['role'] -and [string]$e.role) {
        $role = ' role=' + [string]$e.role
    }
    $uuid = ''
    if ($e.PSObject.Properties['agent_uuid'] -and [string]$e.agent_uuid) {
        $uuid = ' uuid=' + [string]$e.agent_uuid
    }
    $target = ''
    if ($e.PSObject.Properties['to'] -and [string]$e.to) {
        $target = ' -> ' + [string]$e.to
    }
    Write-Host ("{0} [{1}{2}] {3}/{4}: {5}{6}{7}{8}" -f $e.ts_utc, $e.agent, $target, $e.type, $e.status, $e.message, $scope, $role, $uuid)
}
