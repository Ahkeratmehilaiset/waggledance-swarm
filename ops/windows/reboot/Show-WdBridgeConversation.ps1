#requires -Version 5.1
<#
.SYNOPSIS
    Read-only, color-coded bridge discussion in the current console host.
.DESCRIPTION
    Replays at most InitialTail physical rows, then follows bounded byte deltas.
    Heartbeat/liveness, wake and message ACK records are hidden. Labels remain
    textual. The view is advisory: no ACK, delivery, task or approval authority.
    Reader cursors live only in memory. Rotation/truncation announces a possible
    history gap before a fresh bounded replay; invalid records retain the cursor.
    InitialTail 0 skips existing rows. A local named mutex prevents duplicate
    viewers for the same normalized runtime path in this Windows session.
    A FOR YOU strip above the stream lists what waits for the operator, computed
    only from structured decision payloads (pr, head, class, ci, merge_commit) of
    lanes whose agent_uuid matches the pinned identity registry. It counts only what
    needs the operator's own act: a class a PR head with both RCO passes and no open
    objection, and a PR head that Lead or Tools referred to him (decision row with
    status operator_decision_required and that payload boolean true; it states that
    a decision is needed, never an approval). Each is shown with the Lead and Tools
    build votes and the CI a reviewer reported. A class b head with a pass is named
    as lane-owned, and a head with both passes but no single stated class is named
    as classification needed; neither is counted. Every open objection is shown: it
    outranks a pass and stays until the same reviewer passes again (an unproven
    objection still shows, marked). A newer head drops the votes, the class and the
    referral of the older one; a merge
    commit named by a verified lane clears the PR; a complete PR with no row for 12h
    of bridge time folds to maybe merged. Agent and type filters never hide it.
    With -WakeFleetPath (passed by the coordinating launcher) one WAKE row below the
    strip says per lane whether the lane can be woken right now. The row is computed by
    tools/wd_wake_guard.ps1 from the fleet record the launcher wrote (fleet run id, boot
    start, lanes with their waiter folders) and from each lane's waiter lock and lease;
    -WakeWorkPath optionally names the open-work record of the shared wake state
    machine. Whatever cannot be read is shown as "cannot tell", never as listening.
    When the fleet record advertises an index state record (newer launchers), the row
    starts with the state of the wake index: first index published (the first snapshot of
    this fleet start, not a claim that later rows are indexed), index building, a
    partial last row with coverage pending, index failed, or index state not known.
    The guard is loaded only from inside the installed bundle with the SHA-256 that the
    deployment manifest lists for it, and only when that manifest is the one the launcher
    vouched for (WD_REBOOT_EXPECTED_MANIFEST_HASH); or in a source tree from inside the git
    checkout.
    Without -WakeFleetPath there is no row and nothing of this is read.
    This script never starts processes, consumes queues, or writes runtime files.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $RuntimeRoot,
    [string] $ReaderPath = '',
    [ValidateRange(100, 60000)] [int] $PollIntervalMs = 1000,
    [ValidateRange(0, 100000)] [int] $MaxIterations = 0,
    [ValidateRange(0, 1000)] [int] $InitialTail = 40,
    [ValidateLength(0, 128)] [string] $AgentFilter = '',
    [ValidateLength(0, 128)] [string] $TypeFilter = '',
    [ValidateLength(0, 260)] [string] $WakeFleetPath = '',
    [ValidateLength(0, 260)] [string] $WakeWorkPath = '',
    [ValidateLength(0, 260)] [string] $WakeGuardPath = '',
    [ValidateLength(0, 260)] [string] $CapacityViewPath = '',
    [ValidateLength(0, 260)] [string] $CapacityReaderPath = '',
    [switch] $PlainText
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Get-WdConversationField {
    param($Event, [string] $Name)
    if ($null -ne $Event -and $null -ne $Event.PSObject.Properties[$Name]) {
        return [string]$Event.PSObject.Properties[$Name].Value
    }
    return ''
}

function ConvertTo-WdConversationText {
    param([AllowEmptyString()] [string] $Text, [int] $Limit = 1200)
    $truncated = $Text.Length -gt $Limit
    if ($truncated) { $Text = $Text.Substring(0, $Limit) }
    # Remove terminal commands, then replace controls and Unicode format/line
    # separators. Even an incomplete escape at the display bound becomes inert.
    $Text = [regex]::Replace($Text, '\x1B\[[0-?]*[ -/]*[@-~]', '')
    $Text = [regex]::Replace($Text, '\x1B\][^\x07\x1B]*(?:\x07|\x1B\\)', '')
    $Text = [regex]::Replace($Text, '[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]', ' ')
    if ($truncated) { $Text += ' [truncated]' }
    return $Text
}

function Get-WdConversationSuppression {
    param($Event)
    $kind = Get-WdConversationField $Event 'type'
    $status = Get-WdConversationField $Event 'status'
    if ($kind -in @('heartbeat', 'liveness')) { return 'hb' }
    if ($kind -in @('wake', 'wake_request') -or $kind -like 'wake_*' -or $status -like 'wake_*') { return 'wake' }
    if ($kind -eq 'message' -and $status -in @('ack', 'received', 'seen', 'acknowledged')) { return 'ack' }
    return ''
}

# The FOR YOU strip: what waits for the operator, computed only from structured decisions
# (payload pr/head, never message text) of lanes whose agent_uuid matches the pinned identity
# registry. Lane names are matched exactly.
# It counts only what needs his own act: a class a pull request with both reviewer passes at
# the current head, and a pull request that Lead or Tools referred to him with a decision row
# of status operator_decision_required whose payload carries operator_decision_required true,
# the pull request and the exact head (for example when the gate refused the consensus merge).
# Such a row says that a decision is needed and why; it never says that he approved anything
# or that the merge checks passed. The same writer takes it back with the boolean false.
# A class b pull request with a pass is the lanes' own and is named as such, not counted.
# Two passes whose rows state no class, or state two different classes, are named as
# "classification needed": never hidden and never counted, because the item may be his.
function Get-WdConversationReviewer {
    param([string] $Agent)
    if ($Agent -ceq 'claude-rco-1') { return 'RCO1' }
    if ($Agent -ceq 'claude-rco-2') { return 'RCO2' }
    return ''
}

function Get-WdConversationObjector {
    # Objections come from every reviewer the stream marks [OBJ], the backup reviewer included:
    # a wider set can only block more. Passes count only from the two recognized RCOs.
    param([string] $Agent)
    $reviewer = Get-WdConversationReviewer $Agent
    if ($reviewer) { return $reviewer }
    if ($Agent -ceq 'claude-rco-3') { return 'RCO3' }
    return ''
}

function Get-WdConversationBuilder {
    param([string] $Agent)
    if ($Agent -ceq 'codex-lead-1') { return 'LEAD' }
    if ($Agent -ceq 'codex-tools-1') { return 'TOOLS' }
    return ''
}

function Get-WdConversationIdentityRegistry {
    # The installed copy first, then the source checkout. $null when neither reads cleanly.
    $sourceRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
    foreach ($candidate in @(
        (Join-Path $PSScriptRoot 'tools-bootstrap/configs/bridge_identity_registry.json'),
        (Join-Path $sourceRoot 'configs/bridge_identity_registry.json')
    )) {
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        try {
            $document = [IO.File]::ReadAllText($candidate) | ConvertFrom-Json -ErrorAction Stop
            $map = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::Ordinal)
            foreach ($property in @($document.identities.PSObject.Properties)) {
                $uuid = [string]$property.Value
                if ($uuid -match '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$') {
                    $map[[string]$property.Name] = $uuid.ToLowerInvariant()
                }
            }
            if ($map.Count -gt 0) { return , $map }
        } catch { }
        return $null
    }
    return $null
}

function Get-WdConversationPayloadField {
    param($Event, [string[]] $Names)
    if ($null -eq $Event -or $null -eq $Event.PSObject.Properties['payload']) { return '' }
    $payload = $Event.PSObject.Properties['payload'].Value
    if ($null -eq $payload -or $payload -is [string] -or $payload -is [ValueType]) { return '' }
    foreach ($name in $Names) {
        $property = $payload.PSObject.Properties[$name]
        if ($null -eq $property -or $null -eq $property.Value) { continue }
        $value = $property.Value
        if ($value -is [string] -or $value -is [int] -or $value -is [long]) { return [string]$value }
    }
    return ''
}

function Get-WdConversationOperatorReferral {
    # 'true', 'false' or '' from payload.operator_decision_required. Only a real JSON boolean
    # counts: a text such as "true" or any other value is no referral and no withdrawal.
    param($Event)
    if ($null -eq $Event -or $null -eq $Event.PSObject.Properties['payload']) { return '' }
    $payload = $Event.PSObject.Properties['payload'].Value
    if ($null -eq $payload -or $payload -is [string] -or $payload -is [ValueType]) { return '' }
    $property = $payload.PSObject.Properties['operator_decision_required']
    if ($null -eq $property -or $property.Value -isnot [bool]) { return '' }
    if ($property.Value) { return 'true' }
    return 'false'
}

function Get-WdConversationResultField {
    # A field of payload.result, the place where a bound reply written with a result object
    # carries its pr and head. Read for the reply verdict of the action log only: formal
    # decisions, the quality line and the FOR YOU strip keep the top-level payload rule.
    param($Event, [string[]] $Names)
    if ($null -eq $Event -or $null -eq $Event.PSObject.Properties['payload']) { return '' }
    $payload = $Event.PSObject.Properties['payload'].Value
    if ($null -eq $payload -or $payload -is [string] -or $payload -is [ValueType]) { return '' }
    $result = $payload.PSObject.Properties['result']
    if ($null -eq $result -or $result.Value -isnot [Management.Automation.PSCustomObject]) { return '' }
    foreach ($name in $Names) {
        $property = $result.Value.PSObject.Properties[$name]
        if ($null -eq $property -or $null -eq $property.Value) { continue }
        $value = $property.Value
        if ($value -is [string] -or $value -is [int] -or $value -is [long]) { return [string]$value }
    }
    return ''
}

function Get-WdConversationUtc {
    param($Event)
    $property = if ($null -ne $Event) { $Event.PSObject.Properties['ts_utc'] } else { $null }
    if ($null -eq $property -or $null -eq $property.Value) { return $null }
    if ($property.Value -is [DateTime]) { return $property.Value.ToUniversalTime() }
    if ($property.Value -is [DateTimeOffset]) { return $property.Value.UtcDateTime }
    $parsed = [DateTimeOffset]::MinValue
    if ([DateTimeOffset]::TryParse([string]$property.Value, [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal, [ref]$parsed)) { return $parsed.UtcDateTime }
    return $null
}

function New-WdConversationForYou {
    param($Registry = $null)
    [pscustomobject]@{
        Items = [ordered]@{}; Tasks = [ordered]@{}; Historical = [long]0; Unverified = [long]0
        Registry = $Registry; LastAt = $null
    }
}

function Test-WdConversationIdentity {
    param($Tracker, $Event, [string] $Agent)
    if ($null -eq $Tracker.Registry -or -not $Tracker.Registry.ContainsKey($Agent)) { return $false }
    $uuid = (Get-WdConversationField $Event 'agent_uuid').ToLowerInvariant()
    return $uuid -ceq $Tracker.Registry[$Agent]
}

function Remove-WdConversationForYouOverflow {
    # Merged PRs go first, then the oldest without an open objection or a referral to the
    # operator: neither is ever pushed out by newer PRs below the hard bound.
    param($Tracker)
    while ($Tracker.Items.Count -gt 8) {
        $victim = $null
        foreach ($key in @($Tracker.Items.Keys)) { if ($Tracker.Items[$key].Merged) { $victim = $key; break } }
        if ($null -eq $victim) {
            foreach ($key in @($Tracker.Items.Keys)) {
                if ($Tracker.Items[$key].Objections.Count -eq 0 -and $Tracker.Items[$key].Handovers.Count -eq 0) {
                    $victim = $key; break
                }
            }
        }
        if ($null -eq $victim) {
            if ($Tracker.Items.Count -le 64) { break }
            $victim = @($Tracker.Items.Keys)[0]
        }
        $Tracker.Items.Remove($victim)
    }
    while ($Tracker.Tasks.Count -gt 64) { $Tracker.Tasks.RemoveAt(0) }
}

function Update-WdConversationForYou {
    # The bounds are applied only after the row has been taken in full, so that the row's own
    # protection (an objection, a referral to the operator) is in place before anything is
    # pushed out: a new protected pull request is never the one that goes.
    param($Tracker, $Event)
    Update-WdConversationForYouItem $Tracker $Event
    Remove-WdConversationForYouOverflow $Tracker
}

function Update-WdConversationForYouItem {
    param($Tracker, $Event)
    $at = Get-WdConversationUtc $Event
    if ($null -ne $at -and ($null -eq $Tracker.LastAt -or $at -gt $Tracker.LastAt)) { $Tracker.LastAt = $at }
    $agent = Get-WdConversationField $Event 'agent'
    $reviewer = Get-WdConversationReviewer $agent
    $objector = Get-WdConversationObjector $agent
    $builder = Get-WdConversationBuilder $agent
    if (-not ($objector -or $builder -or $agent -ceq 'fable-5')) { return }
    $kind = Get-WdConversationField $Event 'type'
    $status = Get-WdConversationField $Event 'status'
    $task = Get-WdConversationField $Event 'task_id'
    $pr = Get-WdConversationPayloadField $Event @('pr', 'pr_number')
    if ($pr -cnotmatch '^[1-9][0-9]{0,6}$') { $pr = '' }
    if (-not $pr -and $task -and $Tracker.Tasks.Contains($task)) { $pr = [string]$Tracker.Tasks[$task] }
    if (-not $pr) { return }
    $head = (Get-WdConversationPayloadField $Event @('head', 'exact_head', 'head_sha')).ToLowerInvariant()
    if ($head -cnotmatch '^[0-9a-f]{40}$') { $head = '' }
    $merged = (Get-WdConversationPayloadField $Event @('merge_commit')).ToLowerInvariant()
    $isPass = $objector -and $kind -ceq 'decision' -and $status -ceq 'rco_pass'
    $isBuild = $builder -and $kind -ceq 'decision' -and $status -ceq 'build_consensus_pass'
    # Objection types and statuses match case-insensitively, as the stream's objection rows do:
    # a wider match can only block more, never hide an objection.
    $isObjection = $objector -and ($kind -eq 'finding' -or $status -in @('changes_requested', 'rco_reject', 'rco_fail', 'review_failed'))
    $isMerge = $merged -cmatch '^[0-9a-f]{40}$'
    # The gate's own writers refer a pull request to the operator with a decision row of
    # status operator_decision_required and the boolean true, and take it back with false.
    $handover = if ($builder -and $kind -ceq 'decision') { Get-WdConversationOperatorReferral $Event } else { '' }
    if ($handover -ceq 'true' -and $status -cne 'operator_decision_required') { $handover = '' }
    if (-not ($isPass -or $isBuild -or $isObjection -or $isMerge -or $head)) { return }
    if (($isPass -or $isBuild -or $handover) -and -not $head) { return }
    $verified = Test-WdConversationIdentity $Tracker $Event $agent
    if (-not $verified -and -not $isObjection) {
        # A claimed pass, build vote, head or merge whose identity is not proven changes nothing.
        $Tracker.Unverified++
        return
    }
    $item = $Tracker.Items[$pr]
    if ($null -eq $item) {
        if (-not ($isPass -or $isBuild -or $isObjection -or $handover -ceq 'true')) { return }
        $item = [pscustomobject]@{ Pr = $pr; Head = $head; Heads = @{}; Passes = @{}; Builds = @{}
            Ci = ''; CiBy = ''; CiAt = $null; Objections = [ordered]@{}; Merged = $false; LastAt = $at
            Classes = @{}; Handovers = [ordered]@{} }
        if ($head) { $item.Heads[$head] = $true }
        $Tracker.Items[$pr] = $item
    }
    if ($verified -and $task) { $Tracker.Tasks[$task] = $pr }
    if ($null -ne $at -and ($null -eq $item.LastAt -or $at -gt $item.LastAt)) { $item.LastAt = $at }
    if ($isMerge -and $verified) {
        $item.Merged = $true
        $Tracker.Historical += $item.Objections.Count
        $item.Objections.Clear()
        return
    }
    if ($head -and $item.Head -cne $head) {
        if ($item.Heads.ContainsKey($head)) {
            # A late row about an older head: it neither moves the head back nor counts.
            if (-not $isObjection) { return }
        } else {
            # A new head: the passes, build votes and CI of the old head no longer apply, and
            # neither do its class (the paths can differ) and a handover to the operator.
            $item.Heads[$head] = $true
            $item.Head = $head
            $item.Passes = @{}
            $item.Builds = @{}
            $item.Ci = ''; $item.CiBy = ''; $item.CiAt = $null
            $item.Classes = @{}
            $item.Handovers.Clear()
            $item.Merged = $false
        }
    }
    if ($isObjection) {
        # An objection outranks a pass and stays until the same reviewer passes again. One
        # whose identity is not proven still shows, marked, and still blocks.
        $item.Passes.Remove($objector)
        $item.Classes.Remove($objector)
        $item.Objections[$objector] = [pscustomobject]@{ Head = $head; At = $at; Verified = $verified
            Kind = ConvertTo-WdConversationText "$kind/$status" 60 }
        return
    }
    if ($handover -ceq 'true') {
        $item.Handovers[$builder] = [pscustomobject]@{ At = $at
            Reason = ConvertTo-WdConversationText (Get-WdConversationPayloadField $Event @('reason')) 60 }
    } elseif ($handover -ceq 'false') { $item.Handovers.Remove($builder) }   # only its own writer takes it back
    if ($isBuild) {
        $item.Builds[$builder] = $at
        return
    }
    if (-not $isPass) { return }
    if ($item.Objections.Contains($objector)) {
        $item.Objections.Remove($objector)
        $Tracker.Historical++
    }
    # The backup reviewer's pass only retires its own objection; it never fills a pass slot.
    if (-not $reviewer) { return }
    $item.Passes[$reviewer] = $at
    # The class each reviewer stated last at this head; a pass row without one keeps it.
    $class = Get-WdConversationPayloadField $Event @('class')
    if ($class -cin @('a', 'b')) { $item.Classes[$reviewer] = $class }
    $ci = Get-WdConversationPayloadField $Event @('ci')
    if ($ci) {
        $item.Ci = ConvertTo-WdConversationText $ci 24
        $item.CiBy = $reviewer
        $item.CiAt = $at
    }
}

function Get-WdConversationItemClass {
    # 'a' or 'b' when every reviewer that stated a class at this head stated the same one;
    # '' when none did or when two reviewers stated different ones (the class is unresolved).
    param($Item)
    $stated = @($Item.Classes.Values | Sort-Object -Unique)
    if ($stated.Count -eq 1) { return [string]$stated[0] }
    return ''
}

function Format-WdConversationPrList {
    param([string[]] $Names)
    if ($Names.Count -le 4) { return $Names -join ' ' }
    return (($Names | Select-Object -First 4) -join ' ') + " +$($Names.Count - 4) more"
}

function Format-WdConversationClock {
    param($At)
    if ($null -eq $At) { return '?' }
    return $At.ToString("HH:mm'Z'", [Globalization.CultureInfo]::InvariantCulture)
}

function Format-WdConversationAge {
    param($At, [DateTime] $Now)
    if ($null -eq $At -or $Now -eq [DateTime]::MinValue) { return '' }
    $minutes = [long][Math]::Max(0, [Math]::Floor(($Now - $At).TotalMinutes))
    if ($minutes -lt 60) { return "${minutes}m" }
    return ('{0}h{1:00}m' -f [Math]::Floor($minutes / 60), ($minutes % 60))
}

function Get-WdConversationForYouLines {
    # $Now = MinValue leaves ages out, so a plain stream reprints only when the state changes.
    # Staleness is measured on the bridge's own clock (the newest row seen), never the wall clock.
    param($Tracker, [DateTime] $Now = [DateTime]::MinValue)
    $ready = [Collections.Generic.List[object]]::new()
    $stale = [Collections.Generic.List[string]]::new()
    $lanes = [Collections.Generic.List[string]]::new()
    $noClass = [Collections.Generic.List[string]]::new()
    $objections = [Collections.Generic.List[string]]::new()
    foreach ($item in @($Tracker.Items.Values)) {
        if ($item.Merged) { continue }
        foreach ($name in @($item.Objections.Keys)) {
            $objection = $item.Objections[$name]
            $chip = if ($objection.Head) { $objection.Head.Substring(0, 8) } else { '?' }
            $mark = if ($objection.Verified) { '' } else { ' identity unverified' }
            $text = "OBJECTION #$($item.Pr) $name $($objection.Kind) at $chip $(Format-WdConversationClock $objection.At)$mark $(Format-WdConversationAge $objection.At $Now)"
            $objections.Add($text.TrimEnd())
        }
        if ($item.Objections.Count -gt 0) { continue }
        $both = $item.Passes.ContainsKey('RCO1') -and $item.Passes.ContainsKey('RCO2')
        $class = Get-WdConversationItemClass $item
        $referred = $item.Handovers.Count -gt 0
        $his = $referred -or ($class -ceq 'a' -and $both)
        $theirs = -not $his -and $class -ceq 'b' -and $item.Passes.Count -ge 1
        $unstated = -not $his -and -not $class -and $both
        if (-not ($his -or $theirs -or $unstated)) { continue }
        # A referral stays until its writer takes it back, the head moves or the PR merges.
        if (-not $referred -and $null -ne $Tracker.LastAt -and $null -ne $item.LastAt -and
            ($Tracker.LastAt - $item.LastAt).TotalHours -ge 12) {
            $stale.Add("#$($item.Pr)")
            continue
        }
        if ($his) { $ready.Add($item) }
        elseif ($theirs) { $lanes.Add("#$($item.Pr)") }
        else { $noClass.Add("#$($item.Pr)@$($item.Head.Substring(0, 8))") }
    }
    # The oldest wait: the item whose last needed pass, or handover, came earliest.
    $oldest = $null
    foreach ($item in $ready) {
        $latest = $null
        foreach ($at in @(@($item.Passes.Values) + @($item.Handovers.Values | ForEach-Object { $_.At }))) {
            if ($null -ne $at -and ($null -eq $latest -or $at -gt $latest)) { $latest = $at }
        }
        if ($null -ne $latest -and ($null -eq $oldest -or $latest -lt $oldest)) { $oldest = $latest }
    }
    $header = if ($null -eq $Tracker.Registry) {
        'FOR YOU ? | identity registry unavailable, no pass counted'
    } else { "FOR YOU $($ready.Count)" }
    $age = Format-WdConversationAge $oldest $Now
    if ($ready.Count -gt 0 -and $age) { $header += " | oldest $age" }
    if ($noClass.Count -gt 0) { $header += " | classification needed: $(Format-WdConversationPrList $noClass.ToArray())" }
    if ($lanes.Count -gt 0) { $header += " | lane-owned: $(Format-WdConversationPrList $lanes.ToArray())" }
    if ($objections.Count -gt 0) { $header += " | open objections $($objections.Count)" }
    if ($stale.Count -gt 0) { $header += " | maybe merged $($stale.Count)" }
    if ($Tracker.Historical -gt 0) { $header += " | historical objections $($Tracker.Historical)" }
    if ($Tracker.Unverified -gt 0) { $header += " | unverified rows $($Tracker.Unverified)" }
    $header += ' | from decision rows only'
    $color = if ($objections.Count -gt 0) { 'Red' } elseif ($ready.Count -gt 0 -or $noClass.Count -gt 0) { 'Yellow' } else { 'DarkGray' }
    $lines = [Collections.Generic.List[object]]::new()
    $lines.Add([pscustomobject]@{ Text = $header; Color = $color })
    foreach ($text in @($objections | Select-Object -First 2)) {
        $lines.Add([pscustomobject]@{ Text = $text; Color = 'Red' })
    }
    if ($objections.Count -gt 2) {
        $lines.Add([pscustomobject]@{ Text = "+$($objections.Count - 2) more objections"; Color = 'Red' })
    }
    foreach ($item in @($ready | Select-Object -First 3)) {
        $marks = foreach ($name in @('RCO1', 'RCO2')) {
            if ($item.Passes.ContainsKey($name)) { "$name pass $(Format-WdConversationClock $item.Passes[$name])" } else { "$name ?" }
        }
        $builds = foreach ($name in @('LEAD', 'TOOLS')) {
            if ($item.Builds.ContainsKey($name)) { "$name build $(Format-WdConversationClock $item.Builds[$name])" } else { "$name no build row" }
        }
        $ci = if ($item.Ci) { "CI reported $($item.Ci) by $($item.CiBy) $(Format-WdConversationClock $item.CiAt)" } else { 'CI ?' }
        $passes = if ($item.Handovers.Count -gt 0) {
            $writer = @($item.Handovers.Keys)[0]
            $why = if ($item.Handovers[$writer].Reason) { ": $($item.Handovers[$writer].Reason)" } else { '' }
            "decision needed$why, referred by $writer $(Format-WdConversationClock $item.Handovers[$writer].At)"
        } else { 'RCO passes 2/2 class a' }
        $lines.Add([pscustomobject]@{ Color = 'White'
            Text = "#$($item.Pr) @$($item.Head.Substring(0, 8)) | $($marks -join ' ') | $($builds -join ' ') | $ci | $passes" })
    }
    if ($ready.Count -gt 3) {
        $lines.Add([pscustomobject]@{ Text = "+$($ready.Count - 3) more ready"; Color = 'White' })
    }
    if ($stale.Count -gt 0) {
        $lines.Add([pscustomobject]@{ Color = 'DarkGray'
            Text = "maybe merged: $($stale -join ' ') (passes complete, no row on them for 12h or more)" })
    }
    return $lines.ToArray()
}

# The action log: per lane, outcomes the bridge can prove (verified identity, each counted once
# by a key), a five-minute spark trail for the last hour, a state, and a quality line in words.
# Bookkeeping (heartbeats, acks, renewals, closeouts, monitor re-arms, plain info rows) never
# counts, and local work without a bridge row is not seen. What counts is the log's own rule,
# separate from the rule that ends a wait: a bound reply counts only as a message with an
# answered status or as a decision with status accepted or rejected. With a PR and a head (both
# at the top level of its payload, or both in its result object) it is a verdict; without them
# it is an answer, once per request and lane. An unbound message with status answered is a
# report: the lane's own word, with no request behind it, once per row. The second count covers
# only the rows this window has read, so it is labelled with the time of the first one until
# the window has a full day, and it says "or more" after a reader restart left rows unread.
# Every recognized reviewer has a fixed row, the backup RCO3 included, so the block never shifts
# when a lane posts its first row.
# The most outcomes kept per lane. Outcomes older than a day go first; if a lane still has more,
# the oldest go and both counts of that lane say "or more" while a dropped one is in their span.
$script:WdConversationOutcomeLimit = 2048
$script:WdConversationLanes = @(
    @{ Agent = 'codex-lead-1'; Label = 'LEAD'; Color = 'Cyan' }
    @{ Agent = 'codex-tools-1'; Label = 'TOOLS'; Color = 'Green' }
    @{ Agent = 'claude-rco-1'; Label = 'RCO1'; Color = 'Yellow' }
    @{ Agent = 'claude-rco-2'; Label = 'RCO2'; Color = 'Magenta' }
    @{ Agent = 'claude-rco-3'; Label = 'RCO3'; Color = 'DarkYellow' }
    @{ Agent = 'fable-5'; Label = 'FABLE'; Color = 'Blue' }
    @{ Agent = 'gemini-build-1'; Label = 'GEMINI'; Color = 'DarkMagenta' }
    @{ Agent = 'grok-build-1'; Label = 'GROKB'; Color = 'DarkGreen' }
)

function New-WdConversationActionLog {
    param($Registry = $null)
    $lanes = [ordered]@{}
    foreach ($lane in $script:WdConversationLanes) {
        $lanes[$lane.Agent] = [pscustomobject]@{
            Agent = $lane.Agent; Label = $lane.Label; Color = $lane.Color
            Outcomes = [Collections.Generic.List[object]]::new(); LastRow = $null; LastOutcome = $null
            Claim = ''; Requests = [ordered]@{}; Catches = [long]0; Misses = [long]0
            Rounds = [long]0; Merged = [long]0; Dropped = $null
        }
    }
    [pscustomobject]@{
        Registry = $Registry; Lanes = $lanes
        Seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
        SeenOrder = [Collections.Generic.Queue[string]]::new()
        Passes = [ordered]@{}; Objections = [ordered]@{}; Heads = @{}
        HeadOrder = [ordered]@{}; HeadSeq = [long]0; FirstRow = $null; Clock = $null
    }
}

function Add-WdConversationActionKey {
    # True the first time a key is seen. The key set is bounded; the oldest keys go first.
    param($Log, [string] $Key)
    if (-not $Log.Seen.Add($Key)) { return $false }
    $Log.SeenOrder.Enqueue($Key)
    while ($Log.SeenOrder.Count -gt 4096) { [void]$Log.Seen.Remove($Log.SeenOrder.Dequeue()) }
    return $true
}

function Test-WdConversationAnswerRow {
    # True when a bound row is a real answer that ends its sender's part of a wait. The viewer is
    # self-contained, so this mirrors Test-BridgeAnswerEvent in
    # .agent-bridge/bin/BridgeEventClassifier.ps1 (the bridge's own closure rule; a parity test
    # holds the two together): receipts, progress notes and new asks are not answers. One
    # deliberate difference: a status ack or acked is a receipt here too.
    param($Event)
    if (-not (Get-WdConversationField $Event 'task_id')) { return $false }
    $kind = Get-WdConversationField $Event 'type'
    $status = Get-WdConversationField $Event 'status'
    if ($status -in @('received', 'seen', 'acknowledged', 'ack', 'acked')) { return $false }
    if ($kind -in @('heartbeat', 'liveness', 'consumer_tick', 'status', 'intent', 'wake_request',
            'triage_disposition')) { return $false }
    if ($kind -eq 'done' -and $status -match
        '(^|[^a-z0-9])(not|no|undone|incomplete|unfinished|unresolved|unverified|unmerged|failed|pending|queued|running|processing)([^a-z0-9]|$)') {
        return $false
    }
    if ($kind -ne 'message') { return $true }
    if ($status -in @('answered', 'answered_plus_reminder', 'answered_after_recovery')) { return $true }
    if ($status -in @('queued', 'queued_for_processing', 'queue_accepted', 'accepted',
            'accepted_for_processing', 'pending', 'started', 'in_progress', 'processing', 'running',
            'request', 'requested', 'open', 'proposal', 'waiting_for_result')) { return $false }
    # A bound message that opens an addressed request of its own is a new ask, unless it closes one.
    $to = @((Get-WdConversationField $Event 'to').Split(',') | Where-Object { $_.Trim() })
    if (-not (Get-WdConversationField $Event 'request_id') -or $to.Count -eq 0) { return $true }
    if ($status -match '^(done|closed|superseded|merged|abandoned|completed|approved|cancelled|canceled|withdrawn)(_|$)') { return $true }
    if ($status -in @('autonomous_merge_receipt','deferred_with_reason','retracted',
            'changes_requested_retracted','changes_requested_withdrawn','finding_retracted','finding_withdrawn',
            'rco_finding_retracted','rco_finding_withdrawn')) { return $true }
    # Match the response-only tokens in BridgeEventClassifier. A pass can request another
    # pass, and a missing or required result does not itself close the wait.
    $tokens = $status.ToLowerInvariant() -csplit '[^a-z0-9]+'
    if ($tokens -cmatch '^(ack|acknowledged|received|seen)$') { return $true }
    if ($tokens -cmatch '^(not|required|needed|missing)$') { return $false }
    if ($tokens -cmatch '^(accepted|answered|approved|closed|done|merged|observed|reported|resolved|superseded|validated|verified)$') { return $true }
    return ($tokens -ccontains 'pass' -and -not ($tokens -cmatch '^(request|requested)$'))
}

function Update-WdConversationActionLog {
    param($Log, $Event)
    $agent = Get-WdConversationField $Event 'agent'
    if (-not $Log.Lanes.Contains($agent)) { return }
    $lane = $Log.Lanes[$agent]
    $kind = Get-WdConversationField $Event 'type'
    $status = Get-WdConversationField $Event 'status'
    if ($kind -cin @('heartbeat', 'liveness')) { return }
    if ($null -eq $Log.Registry -or -not $Log.Registry.ContainsKey($agent) -or
        (Get-WdConversationField $Event 'agent_uuid').ToLowerInvariant() -cne $Log.Registry[$agent]) { return }
    $at = Get-WdConversationUtc $Event
    if ($null -eq $at) { return }
    if ($null -eq $lane.LastRow -or $at -gt $lane.LastRow) { $lane.LastRow = $at }
    # The first verified row read names the start of the window; a later row with an older
    # time (one delivered late) never moves it back.
    if ($null -eq $Log.FirstRow) { $Log.FirstRow = $at }
    $task = Get-WdConversationField $Event 'task_id'
    $pr = Get-WdConversationPayloadField $Event @('pr', 'pr_number')
    if ($pr -cnotmatch '^[1-9][0-9]{0,6}$') { $pr = '' }
    $head = (Get-WdConversationPayloadField $Event @('head', 'exact_head', 'head_sha')).ToLowerInvariant()
    if ($head -cnotmatch '^[0-9a-f]{40}$') { $head = '' }
    $author = ''
    if ($task -cmatch '^([a-z0-9-]+)/' -and $Log.Lanes.Contains($Matches[1])) { $author = $Matches[1] }
    # The order of a PR's heads as the bridge first shows them (any verified row naming the PR and
    # a head, the author's announcements included): a pass on an earlier head never answers an
    # objection to a later one.
    if ($pr -and $head -and -not $Log.HeadOrder.Contains("$pr|$head")) {
        $Log.HeadSeq++
        $Log.HeadOrder["$pr|$head"] = $Log.HeadSeq
        while ($Log.HeadOrder.Count -gt 2048) { $Log.HeadOrder.RemoveAt(0) }
    }

    # State: a claim lasts until the lane releases it or posts done on that task. The raw task id
    # is kept for that match and cut to the display width only when drawn.
    if ($kind -ceq 'claim' -and $status -ceq 'active') { $lane.Claim = $task }
    elseif ($kind -cin @('release', 'done') -and $task -and $lane.Claim -ceq $task) { $lane.Claim = '' }
    $requestId = Get-WdConversationField $Event 'request_id'
    if ($status -ceq 'requested' -and $requestId) {
        $responders = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
        $property = $Event.PSObject.Properties['expected_responders']
        if ($null -ne $property -and $property.Value -is [Management.Automation.PSCustomObject]) {
            foreach ($name in @($property.Value.PSObject.Properties | ForEach-Object { $_.Name })) {
                [void]$responders.Add($name)
            }
        }
        $lane.Requests[$requestId] = [pscustomobject]@{ At = $at; Expected = $responders.Count
            Responders = $responders
            Replies = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal) }
        while ($lane.Requests.Count -gt 16) { $lane.Requests.RemoveAt(0) }
    }
    $replyTo = Get-WdConversationField $Event 'in_reply_to_request_id'
    # A bound reply may carry its pr and head in the result object. The pair comes from one
    # level: the top level when it has both, else the result object when that has both.
    $replyPr = $pr
    $replyHead = $head
    if ($replyTo -and -not ($pr -and $head)) {
        $replyPr = Get-WdConversationResultField $Event @('pr', 'pr_number')
        $replyHead = (Get-WdConversationResultField $Event @('head', 'exact_head', 'head_sha')).ToLowerInvariant()
        if ($replyPr -cnotmatch '^[1-9][0-9]{0,6}$' -or $replyHead -cnotmatch '^[0-9a-f]{40}$') {
            $replyPr = ''
            $replyHead = ''
        }
    }
    # The only bound rows that are work: an answered message, or a decision that accepts or
    # rejects. Receipts (accepted as a message is a queue receipt), progress notes, updates,
    # closed and cancelled rows and closeouts are bookkeeping, with or without a PR head.
    $answered = $kind -ceq 'message' -and $status -cin @('answered', 'answered_plus_reminder', 'answered_after_recovery')
    $ruling = $kind -ceq 'decision' -and $status -cin @('accepted', 'rejected')
    # A renewal named in the result object re-binds an earlier reply verdict the same way.
    $replyRenewal = $replyTo -and [bool](Get-WdConversationResultField $Event @('renewal_of'))
    # Whether this row opens or closes a request of its own lane, read before the request table
    # below changes: a lane's row on its own request is never its answer.
    $ownRequest = $replyTo -and $lane.Requests.Contains($replyTo)
    if ($replyTo -and -not $ownRequest) {
        # The request table is bounded and the request may lie outside the replay, so the
        # requester named in the reply's own binding marks a reply to an own request too.
        $context = $Event.PSObject.Properties['in_reply_to_requester']
        if ($null -ne $context -and $context.Value -is [Management.Automation.PSCustomObject]) {
            $named = $context.Value.PSObject.Properties['agent']
            if ($null -ne $named -and $named.Value -is [string] -and $named.Value -ceq $agent) { $ownRequest = $true }
        }
    }
    if ($status -ceq 'superseded' -and $replyTo) {
        # A requester closeout ends the wait on that request.
        foreach ($other in $Log.Lanes.Values) { if ($other.Requests.Contains($replyTo)) { $other.Requests.Remove($replyTo) } }
    }

    # Outcomes, each counted once.
    $outcome = ''
    $key = ''
    $isPass = $kind -ceq 'decision' -and $status -ceq 'rco_pass'
    # A content-identical renewal re-binds an earlier verdict; it is bookkeeping, not new work.
    $renewal = [bool](Get-WdConversationPayloadField $Event @('renewal_of'))
    $isObjection = (Get-WdConversationObjector $agent) -and
        ($kind -eq 'finding' -or $status -in @('changes_requested', 'rco_reject', 'rco_fail', 'review_failed'))
    if ($renewal -or $replyRenewal) {
        $outcome = ''
    } elseif ($kind -ceq 'decision' -and $pr -and $head -and
        $status -cin @('rco_pass', 'changes_requested', 'rco_reject', 'rco_fail', 'review_failed', 'build_consensus_pass')) {
        $outcome = 'verdict'; $key = "verdict|$agent|$status|$pr|$head"
    } elseif ($isObjection) {
        $outcome = 'verdict'; $key = "verdict|$agent|objection|$pr|$head|$task"
    } elseif ($kind -ceq 'test' -and $head) {
        $outcome = 'test'; $key = "test|$agent|$pr|$head"
    } elseif ($kind -ceq 'done' -and $task) {
        $outcome = 'done'; $key = "done|$agent|$task"
    } elseif ($replyTo -and -not ($answered -or $ruling)) {
        # A bound row that is not a reply is bookkeeping whatever it names: it is no verdict,
        # no pushed head and no answer.
        $outcome = ''
    } elseif ($replyTo -and $replyPr -and $replyHead -and -not $ownRequest -and
        $author -cne $agent -and $Log.Heads["author|$replyPr"] -cne $agent) {
        # A bound reply that names a PR head is a verdict on it. A lane's reply to its own
        # request, and the author's own reply (by the task id, or by the author the log already
        # knows for the PR), is no verdict.
        $outcome = 'verdict'; $key = "verdict|$agent|reply|$replyPr|$replyHead"
    } elseif ($author -ceq $agent -and $pr -and $head) {
        # The author's own row naming a new head of its PR: a pushed head.
        $outcome = 'head'; $key = "head|$pr|$head"
    } elseif ($replyTo -and -not $ownRequest) {
        # A bound answer that names no PR head; each request counts once per lane.
        $outcome = 'answer'; $key = "answer|$agent|$replyTo"
    } elseif (-not $replyTo -and $answered -and $task) {
        # The lane's own word that it delivered something, with no request behind it. The row
        # time makes a replay the same row.
        $outcome = 'report'; $key = "report|$agent|$task|$($at.Ticks)"
    }
    if ($replyTo -and (Test-WdConversationAnswerRow $Event)) {
        # Only a real answer from a lane the request named ends that lane's part of the wait.
        foreach ($other in $Log.Lanes.Values) {
            if (-not $other.Requests.Contains($replyTo)) { continue }
            $request = $other.Requests[$replyTo]
            if ($request.Responders.Contains($agent)) { [void]$request.Replies.Add($agent) }
        }
    }
    if ($outcome -and (Add-WdConversationActionKey $Log $key)) {
        $lane.Outcomes.Add([pscustomobject]@{ At = $at; Kind = $outcome })
        # Age is measured from the row just read. A row may be dated up to five minutes ahead
        # of the clock, so an outcome leaves only when it is a day and those five minutes older
        # than the row: the display filters by age, and nothing it still counts is removed. A
        # row dated further ahead removes nothing, so one such row cannot empty the list. The
        # clock is the wall clock; a replay that renders at another time sets Clock on the log,
        # so rows are taken in and counted against one and the same clock.
        $clock = if ($null -ne $Log.Clock) { [DateTime]$Log.Clock } else { [DateTime]::UtcNow }
        if ($at -le $clock.AddMinutes(5)) {
            while ($lane.Outcomes.Count -gt 1 -and ($at - $lane.Outcomes[0].At).TotalMinutes -ge 1445) {
                $lane.Outcomes.RemoveAt(0)
            }
        }
        while ($lane.Outcomes.Count -gt $script:WdConversationOutcomeLimit) {
            $gone = $lane.Outcomes[0].At
            if ($null -eq $lane.Dropped -or $gone -gt $lane.Dropped) { $lane.Dropped = $gone }
            $lane.Outcomes.RemoveAt(0)
        }
        if ($null -eq $lane.LastOutcome -or $at -gt $lane.LastOutcome) { $lane.LastOutcome = $at }
    }

    # Quality, in words, from verdicts tied to a PR and an exact head.
    $merged = (Get-WdConversationPayloadField $Event @('merge_commit')).ToLowerInvariant()
    if ($pr -and $merged -cmatch '^[0-9a-f]{40}$' -and (Add-WdConversationActionKey $Log "merged|$pr")) {
        $owner = $Log.Heads["author|$pr"]
        if ($owner -and $Log.Lanes.Contains($owner)) { $Log.Lanes[$owner].Merged++ }
    }
    if ($renewal -or -not ($pr -and $head -and ($isPass -or $isObjection))) { return }
    # A replayed row (same reviewer, kind, status, PR, head and row time) moves nothing: only a
    # row seen for the first time changes the pending objections, so a replay of an old
    # objection or of an old withdrawing pass can never hide a newer objection.
    if (-not (Add-WdConversationActionKey $Log "quality|$agent|$kind|$status|$pr|$head|$($at.Ticks)")) { return }
    if ($author) { $Log.Heads["author|$pr"] = $author }
    if ($author -and (Add-WdConversationActionKey $Log "round|$pr|$head")) { $Log.Lanes[$author].Rounds++ }
    if ($isObjection) {
        # The value names this objection instance by its own row time, so a replayed row is the
        # same objection and a new objection after a withdrawal is a new one.
        $Log.Objections["$agent|$pr|$head"] = [string]$at.Ticks
    } else {
        $Log.Passes["$agent|$pr|$head"] = $true
        # This reviewer's open objections on the PR end with this pass. One at this very head is
        # withdrawn: that instance's catch key is spent, so neither a later pass nor a replay of
        # the same row turns it into a catch or a miss; a new objection row at that head afterwards
        # is a new instance and counts again. One at an earlier head is a catch: the author
        # answered it, and only then does every other reviewer who passed the objected head get
        # a miss.
        foreach ($objection in @($Log.Objections.Keys)) {
            $parts = $objection.Split('|')
            if ($parts[0] -cne $agent -or $parts[1] -cne $pr) { continue }
            # A pass on an earlier head than the objected one is a late row: the objection stays.
            $objected = $Log.HeadOrder["$pr|$($parts[2])"]
            $passed = $Log.HeadOrder["$pr|$head"]
            if ($parts[2] -cne $head -and $null -ne $objected -and $null -ne $passed -and $passed -lt $objected) { continue }
            $instance = $Log.Objections[$objection]
            $Log.Objections.Remove($objection)
            $first = Add-WdConversationActionKey $Log "catch|$objection|$instance"
            if ($parts[2] -ceq $head -or -not $first) { continue }
            $lane.Catches++
            foreach ($passer in @($Log.Passes.Keys)) {
                $other = $passer.Split('|')
                if ($other[1] -ceq $pr -and $other[2] -ceq $parts[2] -and $other[0] -cne $agent -and
                    (Add-WdConversationActionKey $Log "miss|$passer")) { $Log.Lanes[$other[0]].Misses++ }
            }
        }
    }
    # Oldest first, so a fresh pass is never the one trimmed.
    foreach ($table in @($Log.Passes, $Log.Objections)) { while ($table.Count -gt 512) { $table.RemoveAt(0) } }
}

function Set-WdConversationActionGap {
    # The reader restarted with a bounded replay, so rows in between were never read: every
    # lane's counts are lower bounds for the spans that hold this moment, and say so.
    param($Log, [DateTime] $At)
    foreach ($lane in $Log.Lanes.Values) {
        if ($null -eq $lane.Dropped -or $At -gt $lane.Dropped) { $lane.Dropped = $At }
    }
}

function Get-WdConversationActionLines {
    param($Log, [DateTime] $Now)
    $lines = [Collections.Generic.List[object]]::new()
    $lines.Add([pscustomobject]@{ Color = 'DarkGray'
        Text = 'ACTIONS last hour, 5-minute trail | outcomes from verified bridge rows this window has read; local work without a row is not counted' })
    # The second count is not a full day until the window has read one. Until then it is
    # labelled with the time of the first row read and counts only outcomes from that time on,
    # so a row with an older time that was read late is not counted under a label it is not in.
    $span = 'since start'
    $from = $null
    if ($null -ne $Log.FirstRow) {
        if (($Now - $Log.FirstRow).TotalMinutes -ge 1440) { $span = '24h' }
        else { $span = "since $(Format-WdConversationClock $Log.FirstRow)"; $from = $Log.FirstRow }
    }
    foreach ($lane in $Log.Lanes.Values) {
        $buckets = New-Object int[] 12
        $hour = 0
        $day = 0
        $kinds = [ordered]@{ head = 0; verdict = 0; test = 0; done = 0; answer = 0; report = 0 }
        foreach ($outcome in $lane.Outcomes) {
            $age = ($Now - $outcome.At).TotalMinutes
            if ($age -lt 0 -or $age -ge 1440) { continue }
            if ($null -eq $from -or $outcome.At -ge $from) { $day++ }
            if ($age -ge 60) { continue }
            $hour++
            $kinds[$outcome.Kind]++
            $buckets[11 - [int][Math]::Floor($age / 5)]++
        }
        $trail = -join ($buckets | ForEach-Object { if ($_ -eq 0) { '.' } elseif ($_ -eq 1) { ':' } else { '*' } })
        $parts = foreach ($name in @($kinds.Keys)) { if ($kinds[$name] -gt 0) { "$($kinds[$name]) $name" } }
        $counts = if ($hour -gt 0) { $parts -join ' ' } else { 'no outcome' }
        # A dropped outcome or a reader restart inside a span makes that count a lower bound.
        $droppedAge = if ($null -ne $lane.Dropped) { ($Now - $lane.Dropped).TotalMinutes } else { -1 }
        $hourMore = if ($droppedAge -ge 0 -and $droppedAge -lt 60) { ' or more' } else { '' }
        if ($hourMore -and $hour -eq 0) { $counts = 'not all rows read'; $hourMore = '' }
        $dayMore = if ($droppedAge -ge 0 -and $droppedAge -lt 1440) { ' or more' } else { '' }
        $open = @($lane.Requests.Values | Where-Object { $_.Expected -gt 0 -and $_.Replies.Count -lt $_.Expected })
        $state = if ($lane.Claim) { "on a claim: $(ConvertTo-WdConversationText $lane.Claim 60)" }
            elseif ($open.Count -gt 0) {
                $first = $open[0]
                "waiting on $($first.Expected - $first.Replies.Count) of $($first.Expected) replies since $(Format-WdConversationClock $first.At)"
            } elseif ($null -ne $lane.LastRow) { "no bridge action since $(Format-WdConversationClock $lane.LastRow)" }
            else { 'no row seen' }
        $quality = @()
        if ($lane.Catches -gt 0 -or $lane.Misses -gt 0 -or $lane.Label -like 'RCO*') {
            $quality += "catches fixed $($lane.Catches), misses $($lane.Misses)"
        }
        if ($lane.Rounds -gt 0 -or $lane.Merged -gt 0) { $quality += "review rounds $($lane.Rounds), merged $($lane.Merged)" }
        $quality = if ($quality.Count -gt 0) { ' | ' + ($quality -join '; ') } else { '' }
        # The pulse: a new outcome lights the row white, then its lane color with +new; the
        # +new marker stays a minute, so the view says the same without motion.
        $new = ''
        $color = $lane.Color
        if ($null -ne $lane.LastOutcome) {
            $since = ($Now - $lane.LastOutcome).TotalSeconds
            if ($since -ge 0 -and $since -lt 1.5) { $color = 'White' }
            if ($since -ge 0 -and $since -lt 60) { $new = ' +new' }
        }
        if ($hour -eq 0 -and -not $lane.Claim) { $color = 'DarkGray' }
        $label = $lane.Label.PadRight(6)
        $lines.Add([pscustomobject]@{ Color = $color
            Text = "$label $trail$new | $counts$hourMore 1h, $day$dayMore $span | $state$quality" })
    }
    return $lines.ToArray()
}

function Get-WdConversationLaneStyle {
    param([string] $Agent)
    switch -Regex ($Agent) {
        '^codex-lead-'   { @{ Lane='codex-lead-1';   Vendor='CX'; Role='LEAD';   Color='Cyan';        Voting=$true }; break }
        '^codex-tools-'  { @{ Lane='codex-tools-1';  Vendor='CX'; Role='TOOLS';  Color='Green';       Voting=$true }; break }
        '^claude-rco-1$' { @{ Lane='claude-rco-1';   Vendor='CL'; Role='RCO1';   Color='Yellow';      Voting=$true }; break }
        '^claude-rco-2$' { @{ Lane='claude-rco-2';   Vendor='CL'; Role='RCO2';   Color='Magenta';     Voting=$true }; break }
        '^claude-rco-3$' { @{ Lane='claude-rco-3';   Vendor='CL'; Role='RCO3';   Color='DarkYellow';  Voting=$true }; break }
        '^fable-'        { @{ Lane='fable-5';        Vendor='CL'; Role='FABLE';  Color='Blue';        Voting=$true }; break }
        '^grok-build-'   { @{ Lane='grok-build-1';   Vendor='GR'; Role='GROKB';  Color='DarkGreen';   Voting=$false }; break }
        '^gemini-build-' { @{ Lane='gemini-build-1'; Vendor='GE'; Role='GEMINI'; Color='DarkMagenta'; Voting=$false }; break }
        '^grok-'         { @{ Lane='grok-scout-1';   Vendor='GR'; Role='GROK';   Color='DarkCyan';    Voting=$false }; break }
        default          { @{ Lane='';               Vendor='';   Role='OTHER'; Color='Gray';        Voting=$false } }
    }
}

# Colour names stay the sixteen console names everywhere in this file. Two of them are too close
# to common backgrounds (measured 2026-12-03: in the classic Windows PowerShell console
# DarkMagenta is the background itself and Magenta has a contrast of 2.5 to 1; in Windows
# Terminal they have 2.4 and 3.2), so a console that takes 24-bit colour sequences draws them in
# a lighter shade. Everywhere, a colour equal to the console background is replaced, so no row
# is drawn in the background colour in any sixteen-colour scheme.
$script:WdConversationShades = @{ DarkMagenta = @(165, 170, 255); Magenta = @(245, 130, 235) }
$script:WdConversationShadeHost = $null

function Test-WdConversationShadeHost {
    # True when this host is a console that processes 24-bit colour sequences. Decided once.
    if ($null -ne $script:WdConversationShadeHost) { return $script:WdConversationShadeHost }
    $supported = $false
    try {
        $property = $Host.UI.PSObject.Properties['SupportsVirtualTerminal']
        $supported = $Host.Name -eq 'ConsoleHost' -and -not [Console]::IsOutputRedirected -and
            $null -ne $property -and $property.Value -eq $true
    } catch { $supported = $false }
    $script:WdConversationShadeHost = $supported
    return $supported
}

function Resolve-WdConversationColor {
    # The named colour to draw with, and the 24-bit shade when one applies. Background and
    # ShadeHost are parameters for the tests; the defaults ask the console.
    param([string] $Color, [string] $Background = '', $ShadeHost = $null)
    if (-not $Background) {
        # Only a real console has a background to avoid; captured output keeps the names.
        try { if (-not [Console]::IsOutputRedirected) { $Background = [string][Console]::BackgroundColor } }
        catch { $Background = '' }
    }
    if ($null -eq $ShadeHost) { $ShadeHost = Test-WdConversationShadeHost }
    $shade = $null
    # The shades are light, made for a dark background; on a light one the names are used.
    $light = $Background -in @('Gray', 'White', 'Yellow', 'Cyan')
    if ($ShadeHost -and -not $light -and $script:WdConversationShades.ContainsKey($Color)) {
        $shade = $script:WdConversationShades[$Color]
    }
    $name = $Color
    if ($name -eq $Background) { $name = if ($light) { 'Black' } else { 'Gray' } }
    [pscustomobject]@{ Name = $name; Shade = $shade }
}

function Write-WdConversationHostLine {
    # One stream line in its colour; every coloured stream line of the viewer is written here.
    param([AllowEmptyString()] [string] $Text, [string] $Color = 'Gray')
    $resolved = Resolve-WdConversationColor $Color
    if ($null -ne $resolved.Shade) {
        $escape = [char]27
        $Text = "$escape[38;2;$($resolved.Shade -join ';')m$Text$escape[39m"
    }
    Write-Host $Text -ForegroundColor $resolved.Name
}

function Format-WdConversationLaneName {
    param([string] $Agent, $Style, [switch] $Speaker)
    if ($Agent -cnotmatch '\A[a-z][a-z0-9_-]{1,32}\z') { return '<UNKNOWN>' }
    if ($Agent -cne $Style.Lane) { return "<$Agent>" }
    $label = "$($Style.Vendor) $($Style.Role)"
    if (-not $Speaker) { return $label }
    if ($Style.Voting) { return "[$label]" }
    return "<$label>"
}

function Format-WdConversationEvent {
    param($Event)
    $kind = Get-WdConversationField $Event 'type'
    $status = Get-WdConversationField $Event 'status'
    $agent = Get-WdConversationField $Event 'agent'
    # Match the original identifiers, never a lookalike produced by sanitizing text.
    $agentKey = if ($agent.Length -le 128 -and $agent -cnotmatch '[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]') { $agent }
    $kindKey = if ($kind.Length -le 128 -and $kind -cnotmatch '[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]') { $kind }
    # Reviewer names are exact; bridge event types and statuses are case-insensitive.
    $objection = $agentKey -cin @('claude-rco-1', 'claude-rco-2', 'claude-rco-3') -and
        ($kindKey -eq 'finding' -or ($kindKey -in @('decision', 'rco_review') -and
            $status -in @('changes_requested', 'rco_reject', 'rco_fail', 'review_failed')))
    $severity = Get-WdConversationField $Event 'severity'
    $style = Get-WdConversationLaneStyle $agent
    $color = $style.Color
    $role = $style.Role
    $speaker = Format-WdConversationLaneName $agentKey $style -Speaker
    $alert = ''
    if ($severity -in @('error', 'critical', 'fatal') -or $status -in @('error', 'failed', 'failure')) {
        $color = 'Red'
        $alert = ' [ERROR]'
    } elseif ($severity -in @('warning', 'warn') -or $status -in @('warning', 'warn')) {
        $color = 'Yellow'
        $alert = ' [WARN]'
    }
    if ($objection) {
        $color = 'Red'
        $alert = ' [OBJ]' + $alert
    }
    $timestamp = ConvertTo-WdConversationText (Get-WdConversationField $Event 'ts_utc') 64
    $screenTime = '--:--'
    $culture = [Globalization.CultureInfo]::InvariantCulture
    $parsedTime = [DateTimeOffset]::MinValue
    # PowerShell versions differ: ConvertFrom-Json may materialize ISO dates.
    $timeProperty = $Event.PSObject.Properties['ts_utc']
    if ($null -ne $timeProperty -and
        ($timeProperty.Value -is [DateTime] -or $timeProperty.Value -is [DateTimeOffset])) {
        $screenTime = $timeProperty.Value.ToUniversalTime().ToString("HH:mm'Z'", $culture)
    } elseif ($timestamp -cmatch '^\d{4}-\d{2}-\d{2}T.*(?:Z|[+-]\d{2}:\d{2})$' -and
        [DateTimeOffset]::TryParse($timestamp, $culture, [Globalization.DateTimeStyles]::None, [ref]$parsedTime)) {
        $screenTime = $parsedTime.ToUniversalTime().ToString("HH:mm'Z'", $culture)
    }
    $agent = ConvertTo-WdConversationText $agent 80
    $kind = ConvertTo-WdConversationText $kind 80
    $status = ConvertTo-WdConversationText $status 80
    $severity = ConvertTo-WdConversationText $severity 40
    $message = ConvertTo-WdConversationText (Get-WdConversationField $Event 'message')
    if (-not $agent) { $agent = 'unknown-agent' }
    if (-not $kind) { $kind = 'unknown-type' }
    if (-not $status) { $status = 'unknown-status' }
    $severityLabel = if ($severity) { " [severity:$severity]" } else { '' }
    $recipientField = Get-WdConversationField $Event 'to'
    $taskId = Get-WdConversationField $Event 'task_id'
    $recipient = ConvertTo-WdConversationText $recipientField 80
    $task = ConvertTo-WdConversationText $taskId 160
    $routing = if ($recipient) { " [to:$recipient]" } else { '' }
    if ($task) { $routing += " [task:$task]" }
    $screenRouting = ''
    $recipients = @($recipientField -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($recipients.Count) {
        $recipientStyle = Get-WdConversationLaneStyle $recipients[0]
        $screenRouting = " -> $(Format-WdConversationLaneName $recipients[0] $recipientStyle)"
        if ($recipients.Count -gt 1) { $screenRouting += "+$($recipients.Count - 1)" }
    }
    $taskTail = ($taskId.TrimEnd('/') -split '/')[-1] -replace '[^a-zA-Z0-9_.-]', '_'
    if ($taskTail) {
        if ($taskTail.Length -gt 15) { $taskTail = '~' + $taskTail.Substring($taskTail.Length - 14) }
        $screenRouting += " #$taskTail"
    }
    [pscustomobject]@{
        Text = "$timestamp [$agent] [$kind/$status] [$role]$alert$severityLabel$routing $message"
        ScreenText = "$screenTime $speaker$alert$screenRouting [$kind/$status] $message"
        Color = $color
        Agent = $agentKey
        Kind = $kindKey
        AlwaysVisible = $objection
    }
}

function Write-WdConversationEvent {
    param($Event)
    if (Get-WdConversationSuppression $Event) { return }
    $line = Format-WdConversationEvent $Event
    Write-WdConversationHostLine $line.Text $line.Color
}

# The WAKE row: per lane, can the lane be woken right now. It exists only when the coordinating
# launcher passes -WakeFleetPath. The decision is the wake guard's (tools/wd_wake_guard.ps1); this
# file only finds the guard, reads the two small records and shows the row. Every failure here
# is a visible "cannot tell" on the row and never reaches the conversation loop.
function Get-WdConversationOwnFolder {
    param([string] $Path)
    $full = [IO.Path]::GetFullPath($Path)
    # A drive root keeps its separator: "C:" alone would mean the current folder of that drive.
    if ($full.Length -gt 3) { $full = $full.TrimEnd([char[]]@('\', '/')) }
    return $full
}

function Get-WdConversationSourceRoot {
    # The repository root, and only when this script really sits at <root>/ops/windows/reboot.
    # An installed bundle sits elsewhere, and three folders above it is nobody's source tree:
    # there the answer is '' and no fallback file is taken from above the bundle.
    $here = Get-WdConversationOwnFolder $PSScriptRoot
    $root = Get-WdConversationOwnFolder (Join-Path $here '../../..')
    if ((Get-WdConversationOwnFolder (Join-Path $root 'ops/windows/reboot')) -ine $here) { return '' }
    return $root
}

function Resolve-WdConversationWakeGuard {
    # The guard runs inside the operator's window, so only a file this window can vouch for is
    # taken, and that holds for an explicit -WakeGuardPath as well:
    #   installed bundle (a deployment-manifest.json beside this script): the manifest's own bytes
    #     have the SHA-256 the launcher handed down in WD_REBOOT_EXPECTED_MANIFEST_HASH, the file
    #     occupies the designated guard path and its SHA-256 is the one that manifest lists for the
    #     path. Manifest and guard are each read once, within a size cap that is checked before
    #     any buffer is made, and the verified guard bytes themselves are returned as a script
    #     block, so what was checked is what is loaded. A window without the launcher's anchor
    #     (started by hand from a bundle folder) loads no guard;
    #   source tree (this script at <root>/ops/windows/reboot of a git checkout): return the
    #     designated guard under <root>/tools.
    # Everything else returns $null and the row says that the guard is not loaded.
    param([string] $Requested)
    try {
        $here = Get-WdConversationOwnFolder $PSScriptRoot
        $manifestPath = Join-Path $here 'deployment-manifest.json'
        $installed = Test-Path -LiteralPath $manifestPath -PathType Leaf
        if ($installed) {
            $default = Join-Path $here 'tools-bootstrap/tools/wd_wake_guard.ps1'
        } else {
            $root = Get-WdConversationSourceRoot
            if (-not $root -or -not (Test-Path -LiteralPath (Join-Path $root '.git'))) { return $null }
            $default = Join-Path $root 'tools/wd_wake_guard.ps1'
        }
        $candidate = [IO.Path]::GetFullPath($default)
        if ($Requested -and -not $candidate.Equals([IO.Path]::GetFullPath($Requested), [StringComparison]::OrdinalIgnoreCase)) { return $null }
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $null }
        if (-not $installed) { return $candidate }
        $anchor = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
        if ($anchor -cnotmatch '\A[0-9A-Fa-f]{64}\z') { return $null }
        $manifestBytes = Read-WdConversationWakeBytes $manifestPath 2 4194304
        if ($null -eq $manifestBytes -or (Get-WdConversationWakeSha256 $manifestBytes) -ine $anchor) { return $null }
        $files = Get-WdConversationWakeField (ConvertFrom-WdConversationWakeJsonBytes $manifestBytes) 'files'
        $listed = Get-WdConversationWakeField $files 'tools-bootstrap/tools/wd_wake_guard.ps1'
        if ($listed -isnot [string] -or $listed -cnotmatch '\A[0-9A-Fa-f]{64}\z') { return $null }
        $bytes = Read-WdConversationWakeBytes $candidate 1 1048576
        if ($null -eq $bytes -or (Get-WdConversationWakeSha256 $bytes) -ine $listed) { return $null }
        $start = 0
        if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) { $start = 3 }
        $text = (New-Object Text.UTF8Encoding($false, $true)).GetString($bytes, $start, $bytes.Length - $start)
        return [scriptblock]::Create($text)
    } catch { return $null }
}

function Get-WdConversationWakeSha256 {
    param([byte[]] $Bytes)
    $hasher = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($hasher.ComputeHash($Bytes)).Replace('-', '') }
    finally { $hasher.Dispose() }
}

function Read-WdConversationWakeBytes {
    # A whole file, read once and shared with its writer, or $null for a file that is missing or
    # outside the size range. The length is checked before the buffer is made.
    param([string] $Path, [int] $MinBytes, [int] $MaxBytes, [ref] $WriteTimeUtc)
    try {
        $fullPath = [IO.Path]::GetFullPath($Path)
        $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
        if ($null -ne $WriteTimeUtc) {
            # Keep the name and bytes stable while taking the timestamp.
            $share = [IO.FileShare]::Read
        }
        $stream = [IO.File]::Open($fullPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
        try {
            if ($stream.Length -lt $MinBytes -or $stream.Length -gt $MaxBytes) { return $null }
            $bytes = New-Object byte[] ([int]$stream.Length)
            $done = 0
            while ($done -lt $bytes.Length) {
                $read = $stream.Read($bytes, $done, $bytes.Length - $done)
                if ($read -le 0) { return $null }
                $done += $read
            }
            if ($null -ne $WriteTimeUtc) { $WriteTimeUtc.Value = [IO.File]::GetLastWriteTimeUtc($fullPath) }
        } finally { $stream.Dispose() }
        return , $bytes
    } catch { return $null }
}

function ConvertFrom-WdConversationWakeJsonBytes {
    # Strict UTF-8 JSON; $null for anything malformed and for anything that is not an object.
    param([byte[]] $Bytes)
    try {
        if ($null -eq $Bytes) { return $null }
        $start = 0
        if ($Bytes.Length -ge 3 -and $Bytes[0] -eq 0xEF -and $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF) { $start = 3 }
        $text = (New-Object Text.UTF8Encoding($false, $true)).GetString($Bytes, $start, $Bytes.Length - $start)
        $parsed = ConvertFrom-Json -InputObject $text
        if ($parsed -is [Management.Automation.PSCustomObject]) { return $parsed }
        return $null
    } catch { return $null }
}

function Read-WdConversationWakeJson {
    # One small JSON object, read whole within a byte cap and shared with its writer.
    # $null for a missing, empty, oversized or malformed file and for anything that is not an object.
    param([string] $Path, [int] $MaxBytes = 65536)
    return ConvertFrom-WdConversationWakeJsonBytes (Read-WdConversationWakeBytes $Path 2 $MaxBytes)
}

function Get-WdConversationWakeField {
    param($Object, [string] $Name)
    if ($Object -isnot [Management.Automation.PSCustomObject]) { return $null }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) { return $null }
    # The comma keeps a list of one entry a list on its way out of the function.
    return , $property.Value
}

function Read-WdConversationWakeFleet {
    # The launcher's record of this fleet start, schema wd.wake-fleet.v1: fleet_run_id,
    # boot_started_utc, lanes (agent, folder) and optionally closed_on_purpose (agent names) and
    # index_publication (the schema name of the index state record a newer launcher keeps).
    # Lane entries are passed on as they are: the guard gives a bad one its own "cannot tell" row.
    param([string] $Path)
    $bad = { param($why) [pscustomobject]@{ Ok = $false; Reason = $why } }
    $record = Read-WdConversationWakeJson $Path
    if ($null -eq $record) { return & $bad 'fleet record not readable' }
    $schema = Get-WdConversationWakeField $record 'schema'
    if ($schema -isnot [string] -or $schema -cne 'wd.wake-fleet.v1') { return & $bad 'fleet record schema not known' }
    $run = Get-WdConversationWakeField $record 'fleet_run_id'
    if ($run -isnot [string] -or $run -cnotmatch '\A[\x21-\x7E]{1,128}\z') { return & $bad 'fleet run id not valid' }
    $boot = ConvertTo-WdWakeGuardUtc (Get-WdConversationWakeField $record 'boot_started_utc')
    if ($null -eq $boot) { return & $bad 'boot start time not valid' }
    $rawLanes = Get-WdConversationWakeField $record 'lanes'
    if ($rawLanes -isnot [array] -or $rawLanes.Count -lt 1 -or $rawLanes.Count -gt 32) { return & $bad 'lane list not valid' }
    $lanes = foreach ($lane in $rawLanes) {
        [pscustomobject]@{ agent = (Get-WdConversationWakeField $lane 'agent'); folder = (Get-WdConversationWakeField $lane 'folder') }
    }
    $closed = @()
    $rawClosed = Get-WdConversationWakeField $record 'closed_on_purpose'
    if ($null -ne $rawClosed) {
        if ($rawClosed -isnot [array] -or $rawClosed.Count -gt 32 -or @($rawClosed | Where-Object { $_ -isnot [string] }).Count -gt 0) {
            return & $bad 'closed lane list not valid'
        }
        $closed = @($rawClosed)
    }
    # Absent in records of older launchers: then there is no index part on the row at all.
    $index = Get-WdConversationWakeField $record 'index_publication'
    if ($null -ne $index -and $index -isnot [string]) { $index = '?' }
    [pscustomobject]@{ Ok = $true; Reason = ''; FleetRunId = $run; BootStartedUtc = $boot; Lanes = @($lanes); Closed = [string[]]$closed
        IndexSchema = $index }
}

function Test-WdConversationWakePublisher {
    # Is the process that the index state record names alive, and is it the process that wrote
    # the record? A process that started after the record was last written got its number later
    # and is somebody else. Anything that cannot be observed counts as not alive.
    param($ProcessId, [DateTime] $RecordWrittenUtc, [int] $ClockSlackSeconds = 2)
    if ($ProcessId -isnot [int] -and $ProcessId -isnot [long]) { return $false }
    if ($ProcessId -lt 1 -or $ProcessId -gt [int]::MaxValue) { return $false }
    $process = $null
    try {
        $process = [Diagnostics.Process]::GetProcessById([int]$ProcessId)
        if ($process.HasExited) { return $false }
        return ($process.StartTime.ToUniversalTime() -le $RecordWrittenUtc.AddSeconds($ClockSlackSeconds))
    } catch { return $false }
    finally { if ($null -ne $process) { $process.Dispose() } }
}

function Get-WdConversationRoutingStatus {
    param($Fleet, [string] $FleetPath)
    try {
        $fleetFile = [IO.FileInfo]::new([IO.Path]::GetFullPath($FleetPath))
        if ($fleetFile.Name -cne 'wake-fleet.json' -or $fleetFile.Directory.Name -cne $Fleet.FleetRunId) { return $null }
        $routePath = Join-Path $fleetFile.DirectoryName 'wake-routing.json'
        $generationPath = Join-Path $fleetFile.DirectoryName 'wake-log-generation.json'
        foreach ($path in @($fleetFile.DirectoryName, $fleetFile.FullName, $routePath, $generationPath)) {
            if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { return $null }
        }
        $route = Read-WdConversationWakeJson $routePath 4096
        $generation = Get-WdConversationWakeField (Read-WdConversationWakeJson $generationPath 4096) 'generation'
        $run = Get-WdConversationWakeField $route 'fleet_run_id'
        $bound = Get-WdConversationWakeField $route 'log_generation'
        $schema = Get-WdConversationWakeField $route 'schema'
        $mode = Get-WdConversationWakeField $route 'route'
        if ($schema -isnot [string] -or $schema -cne 'wd.wake-routing.v1' -or
            $mode -isnot [string] -or $mode -cnotin @('canonical','mixed') -or
            $run -isnot [string] -or $run -cne $Fleet.FleetRunId -or
            $generation -isnot [string] -or $generation -cnotmatch '\A[0-9a-f]{32}\z' -or
            $bound -isnot [string] -or $bound -cne $generation) { return $null }
        $reason = Get-WdConversationWakeField $route 'reason'
        if ($reason -isnot [string]) { return $null }
        $lost = $reason -cin @('readiness_lost','coverage_failed','publisher_exited')
        $label = 'canonical routing: '
        if ($mode -ceq 'mixed') {
            if (!$lost) { return $null }
            $label = 'native indexed; supervised canonical: '
        } elseif (!$lost -and $reason -cnotin @('operator_selected','publisher_busy','retirement_pending','publication_timeout')) { return $null }
        return [pscustomobject]@{ State = "$mode/$reason"; Text = $label + $reason.Replace('_', ' '); Color = 'Gray' }
    } catch { return $null }
}

function Get-WdConversationWakeIndex {
    # Whether lookups through the wake index can answer yet, from the record a newer launcher
    # advertises in the fleet record (index_publication = wd.wake-index-state.v1): beside the
    # fleet record, wake-index/state.json with fleet_run_id, generation, publisher_pid and state
    # building, awaiting_append, ready or failed. Transient states require a matching
    # run and log generation and an observed live publisher whose start time fits the record.
    # awaiting_append carries no boundary. A ready boundary must match the generation.
    # "first index published" describes that boundary, including after its publisher exits.
    # The PID and write time are used for liveness and age checks.
    # Returns $null when the fleet record advertises no index state (older launcher).
    param($Fleet, [string] $FleetPath)
    $routing = Get-WdConversationRoutingStatus $Fleet $FleetPath
    if ($null -ne $routing) { return $routing }
    if ($null -eq $Fleet.IndexSchema) { return $null }
    $unknown = [pscustomobject]@{ State = 'unknown'; Text = 'index state not known'; Color = 'Yellow' }
    try {
        if ($Fleet.IndexSchema -cne 'wd.wake-index-state.v1') { return $unknown }
        $parent = Split-Path -Parent ([IO.Path]::GetFullPath($FleetPath))
        $local = Get-WdConversationWakeField (Read-WdConversationWakeJson (Join-Path $parent 'wake-log-generation.json') 4096) 'generation'
        if ($local -isnot [string] -or $local -cnotmatch '\A[A-Za-z0-9._:-]{1,128}\z') { return $unknown }
        $statePath = Join-Path $parent 'wake-index\state.json'
        $written = [DateTime]::MinValue
        $record = ConvertFrom-WdConversationWakeJsonBytes (Read-WdConversationWakeBytes $statePath 2 65536 -WriteTimeUtc ([ref]$written))
        if ($null -eq $record) { return $unknown }
        $schema = Get-WdConversationWakeField $record 'schema'
        if ($schema -isnot [string] -or $schema -cne 'wd.wake-index-state.v1') { return $unknown }
        $run = Get-WdConversationWakeField $record 'fleet_run_id'
        $generation = Get-WdConversationWakeField $record 'generation'
        if ($run -isnot [string] -or $run -cne $Fleet.FleetRunId) { return $unknown }
        if ($generation -isnot [string] -or $generation -cne $local) { return $unknown }
        $state = Get-WdConversationWakeField $record 'state'
        if ($state -isnot [string]) { return $unknown }
        if ($state -ceq 'ready') {
            $published = Get-WdConversationWakeField (Get-WdConversationWakeField (Get-WdConversationWakeField $record 'boundary') 'log') 'generation'
            if ($published -isnot [string] -or $published -cne $local) { return $unknown }
            return [pscustomobject]@{ State = 'ready'; Text = 'first index published'; Color = '' }
        }
        if ($state -ceq 'failed') {
            return [pscustomobject]@{ State = 'failed'; Text = 'INDEX FAILED, lanes cannot be woken through it'; Color = 'Red' }
        }
        if ($state -cin @('building', 'awaiting_append')) {
            $slack = if ($state -ceq 'building') { 2 } else { 0 }
            if (-not (Test-WdConversationWakePublisher (Get-WdConversationWakeField $record 'publisher_pid') $written $slack)) { return $unknown }
            if ($state -ceq 'awaiting_append') {
                if ($null -ne $record.PSObject.Properties['boundary']) { return $unknown }
                return [pscustomobject]@{ State = 'awaiting_append'; Text = 'last row incomplete, index coverage pending'; Color = 'Yellow' }
            }
            return [pscustomobject]@{ State = 'building'; Text = 'index building, wake not ready yet'; Color = 'Yellow' }
        }
        return $unknown
    } catch { return $unknown }
}

function Read-WdConversationWakeWork {
    # The open-work record of the shared wake state machine, schema wd.wake-work.v1: written_utc and
    # by_agent (agent -> open_count, oldest_open_utc, turn_begun_utc, turn_completed_utc,
    # turn_records_complete). No path, an unreadable file or a record older than MaxAgeSeconds
    # gives an empty table, which the guard shows as "open work not known" on every row.
    param([string] $Path, [DateTime] $NowUtc, [int] $MaxAgeSeconds = 120)
    $table = @{}
    if (-not $Path) { return $table }
    $record = Read-WdConversationWakeJson $Path 262144
    if ($null -eq $record -or (Get-WdConversationWakeField $record 'schema') -cne 'wd.wake-work.v1') { return $table }
    $written = ConvertTo-WdWakeGuardUtc (Get-WdConversationWakeField $record 'written_utc')
    if ($null -eq $written) { return $table }
    $age = ($NowUtc - $written).TotalSeconds
    if ($age -gt $MaxAgeSeconds -or $age -lt -60) { return $table }
    $byAgent = Get-WdConversationWakeField $record 'by_agent'
    if ($byAgent -isnot [Management.Automation.PSCustomObject]) { return $table }
    foreach ($property in $byAgent.PSObject.Properties) {
        if ($table.Count -ge 32) { break }
        if ($property.Name -cmatch '\A[a-z][a-z0-9_-]{1,32}\z' -and $property.Value -is [Management.Automation.PSCustomObject]) {
            $table[$property.Name] = $property.Value
        }
    }
    return $table
}

function New-WdConversationWake {
    param([string] $FleetPath, [string] $WorkPath)
    [pscustomobject]@{
        Enabled = [bool]$FleetPath; FleetPath = $FleetPath; WorkPath = $WorkPath
        Tracker = $null; RunId = ''; NextAt = [DateTime]::MinValue
        Text = ''; Color = 'Gray'; Mark = ''; PrintedMark = $null
    }
}

function Update-WdConversationWake {
    # One pass over the lanes at most every IntervalSeconds. Mark holds the states and grades
    # without the ages, so a plain stream can print the row only when something really changed.
    param($Wake, [DateTime] $NowUtc, [int] $IntervalSeconds = 5)
    if (-not $Wake.Enabled -or $NowUtc -lt $Wake.NextAt) { return }
    $Wake.NextAt = $NowUtc.AddSeconds($IntervalSeconds)
    $text = ''
    $color = 'Yellow'
    $mark = ''
    try {
        if ($null -eq (Get-Command Get-WdWakeGuardSnapshot -CommandType Function -ErrorAction SilentlyContinue)) {
            $text = 'WAKE cannot tell, wake guard not loaded'
        } else {
            $fleet = Read-WdConversationWakeFleet $Wake.FleetPath
            if (-not $fleet.Ok) { $text = 'WAKE cannot tell, ' + $fleet.Reason }
            else {
                # The guard's memory of who was missing since when belongs to one fleet start.
                if ($null -eq $Wake.Tracker -or $Wake.RunId -cne $fleet.FleetRunId) {
                    $Wake.Tracker = New-WdWakeGuardTracker
                    $Wake.RunId = $fleet.FleetRunId
                }
                $work = Read-WdConversationWakeWork $Wake.WorkPath $NowUtc
                # The guard returns its rows as one array; taking it into a variable keeps it whole.
                $rows = Get-WdWakeGuardSnapshot -Tracker $Wake.Tracker -Lanes $fleet.Lanes -NowUtc $NowUtc `
                    -FleetRunId $fleet.FleetRunId -BootStartedUtc $fleet.BootStartedUtc -WorkByAgent $work `
                    -ClosedOnPurpose $fleet.Closed
                $rows = @($rows)
                $text = Get-WdWakeGuardLine -Rows $rows -Width 400
                $grades = @($rows | ForEach-Object { [string]$_.grade })
                $color = if ($grades -ccontains 'alert') { 'Red' } elseif ($grades -ccontains 'warn') { 'Yellow' }
                    elseif ($grades -ccontains 'info') { 'Gray' } else { 'DarkGray' }
                $mark = @($rows | ForEach-Object { "$($_.agent):$($_.state)/$($_.grade)" }) -join ','
                # The lanes' rows stay as the guard gave them; the index part goes in front,
                # where a narrow window still shows it, and can only make the colour graver.
                $index = Get-WdConversationWakeIndex $fleet $Wake.FleetPath
                if ($null -ne $index) {
                    if ($text.StartsWith('WAKE ', [StringComparison]::Ordinal)) { $text = 'WAKE ' + $index.Text + ' | ' + $text.Substring(5) }
                    else { $text = 'WAKE ' + $index.Text + ' | ' + $text }
                    if ($index.Color -ceq 'Red' -or ($index.Color -ceq 'Yellow' -and $color -cne 'Red')) { $color = $index.Color }
                    $mark = 'index:' + $index.State + ',' + $mark
                }
            }
        }
    } catch {
        $text = 'WAKE cannot tell, wake guard failed'
        $color = 'Yellow'
    }
    if (-not $mark) { $mark = $text }
    $Wake.Text = ConvertTo-WdConversationText $text 400
    $Wake.Color = $color
    $Wake.Mark = $mark
}

# The CAPACITY strip (capacity train slice H, operator go 2026-12-07): one read-only lane view
# document (wd.capacity-lane-view.v1). Its source is the installed capacity status reader
# (-CapacityReaderPath: Get-WdCapacityStatus.ps1 -View Lanes -Json, the contract slice F ships; only
# the designated file beside this script, hash-checked like the wake guard) or a document file
# (-CapacityViewPath, used by tests). The viewer never asks a provider, never runs the
# collector and never writes. It asks at most once a minute, waits for the reader without blocking
# the screen, and ends the reader child after a bounded timeout; a missing, failed, late or invalid
# document is one line, never a viewer failure. Unknown is shown as '?', a
# stale value says stale, a conflicting pool mapping says CONFLICT. Advisory only: nothing here
# allows, blocks or starts any work.
$script:WdCapacitySchema = 'wd.capacity-lane-view.v1'
$script:WdCapacityMaxBytes = 262144
$script:WdCapacityRefreshSeconds = 60
$script:WdCapacityReaderTimeoutSeconds = 20
$script:WdCapacityLiveReader = $null

function New-WdConversationCapacity {
    param([string] $Path, [string] $ReaderPath = '')
    [pscustomobject]@{
        Enabled = -not ([string]::IsNullOrWhiteSpace($Path) -and [string]::IsNullOrWhiteSpace($ReaderPath))
        Path = $Path; ReaderPath = $ReaderPath; Pending = $null
        NextUtc = [DateTime]::MinValue; Lines = @(); Text = ''; PrintedText = ''
    }
}

function ConvertFrom-WdConversationCapacityText {
    # One validation path for the file and the reader output.
    param([string] $Text)
    $fail = { param([string] $Reason) [pscustomobject]@{ Document = $null; Reason = $Reason } }
    try { $document = $Text | ConvertFrom-Json -ErrorAction Stop } catch { return & $fail 'document unreadable' }
    if ($null -eq $document -or $document -is [string] -or $document -is [ValueType] -or $document -is [array]) {
        return & $fail 'document is not an object'
    }
    if ((Get-WdConversationField $document 'schema') -cne $script:WdCapacitySchema) { return & $fail 'wrong schema' }
    $allowed = $document.PSObject.Properties['execution_allowed']
    if ($null -eq $allowed -or -not ($allowed.Value -is [bool]) -or $allowed.Value) {
        return & $fail 'execution_allowed is not false'
    }
    # The top-level shape of the lane view schema: observed_at a date-time, lanes and pools JSON
    # arrays whose every entry is an object. Fields inside an entry may be missing or null; they
    # print as '?'.
    if ($null -eq (ConvertTo-WdCapacityUtc (Get-WdCapacityMember $document 'observed_at'))) {
        return & $fail 'observed_at is not a date-time'
    }
    foreach ($name in 'lanes', 'pools') {
        $member = $document.PSObject.Properties[$name]
        if ($null -eq $member -or -not ($member.Value -is [array])) { return & $fail "$name is not a list" }
        foreach ($entry in $member.Value) {
            if (-not ($entry -is [Management.Automation.PSCustomObject])) { return & $fail "$name entry is not an object" }
        }
    }
    [pscustomobject]@{ Document = $document; Reason = '' }
}

function Resolve-WdConversationCapacityReader {
    # The reader runs inside the operator's window session, so only a file this window can vouch
    # for is started, with the same rule as the wake guard (Resolve-WdConversationWakeGuard): the
    # designated Get-WdCapacityStatus.ps1 beside this script, and nothing else, also when
    # -CapacityReaderPath names another file.
    #   installed bundle (a deployment-manifest.json beside this script): the manifest's own bytes
    #     have the SHA-256 the launcher handed down in WD_REBOOT_EXPECTED_MANIFEST_HASH, and the
    #     reader's bytes have the SHA-256 that manifest lists for Get-WdCapacityStatus.ps1;
    #   source tree (this script at <root>/ops/windows/reboot of a git checkout): the file beside it.
    # Remaining gap: the child reads the file again after this check (check then run). Starting
    # the checked bytes themselves would need them on the child's command line, which the size of
    # the reader does not fit; the window to swap the file is the time between check and start.
    # Returns the full path, or $null (the strip then says the reader is not verified).
    param([string] $Requested)
    try {
        $here = Get-WdConversationOwnFolder $PSScriptRoot
        $manifestPath = Join-Path $here 'deployment-manifest.json'
        $installed = Test-Path -LiteralPath $manifestPath -PathType Leaf
        if (-not $installed) {
            $root = Get-WdConversationSourceRoot
            if (-not $root -or -not (Test-Path -LiteralPath (Join-Path $root '.git'))) { return $null }
        }
        $candidate = [IO.Path]::GetFullPath((Join-Path $here 'Get-WdCapacityStatus.ps1'))
        if ($Requested -and -not $candidate.Equals([IO.Path]::GetFullPath($Requested), [StringComparison]::OrdinalIgnoreCase)) { return $null }
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $null }
        if (-not $installed) { return $candidate }
        $anchor = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
        if ($anchor -cnotmatch '\A[0-9A-Fa-f]{64}\z') { return $null }
        $manifestBytes = Read-WdConversationWakeBytes $manifestPath 2 4194304
        if ($null -eq $manifestBytes -or (Get-WdConversationWakeSha256 $manifestBytes) -ine $anchor) { return $null }
        $files = Get-WdConversationWakeField (ConvertFrom-WdConversationWakeJsonBytes $manifestBytes) 'files'
        $listed = Get-WdConversationWakeField $files 'Get-WdCapacityStatus.ps1'
        if ($listed -isnot [string] -or $listed -cnotmatch '\A[0-9A-Fa-f]{64}\z') { return $null }
        $bytes = Read-WdConversationWakeBytes $candidate 1 1048576
        if ($null -eq $bytes -or (Get-WdConversationWakeSha256 $bytes) -ine $listed) { return $null }
        return $candidate
    } catch { return $null }
}

function New-WdCapacityDrain {
    # One redirected stream, read without blocking. A kept stream holds at most MaxBytes; one more
    # byte marks it over the limit, so the bound holds while reading, not after.
    param([IO.Stream] $Stream, [int] $MaxBytes, [bool] $Keep)
    $size = if ($Keep) { $MaxBytes + 1 } else { 4096 }
    [pscustomobject]@{ Stream = $Stream; Buffer = [byte[]]::new($size); Count = 0; Keep = $Keep
        Task = $null; Done = $false; Over = $false }
}

function Step-WdCapacityDrain {
    param($Drain)
    while (-not $Drain.Done) {
        if ($null -eq $Drain.Task) {
            $offset = if ($Drain.Keep) { $Drain.Count } else { 0 }
            $Drain.Task = $Drain.Stream.ReadAsync($Drain.Buffer, $offset, $Drain.Buffer.Length - $offset)
        }
        if (-not $Drain.Task.IsCompleted) { return }
        $task = $Drain.Task
        $Drain.Task = $null
        if ($task.IsFaulted -or $task.IsCanceled) { $Drain.Done = $true; return }
        $read = $task.Result
        if ($read -le 0) { $Drain.Done = $true; return }
        if ($Drain.Keep) {
            $Drain.Count += $read
            if ($Drain.Count -ge $Drain.Buffer.Length) { $Drain.Over = $true; $Drain.Done = $true; return }
        }
    }
}

function Start-WdConversationCapacityReader {
    # The verified reader runs as a child of this viewer's own host, without a window, with all
    # three streams redirected so nothing it prints reaches the screen; output is read in bounded
    # steps on each viewer turn.
    param([string] $ReaderPath)
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    $info.Arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -View Lanes -Json' -f
        [IO.Path]::GetFullPath($ReaderPath)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $process = [Diagnostics.Process]::Start($info)
    $pending = [pscustomobject]@{
        Process = $process
        Output = New-WdCapacityDrain $process.StandardOutput.BaseStream $script:WdCapacityMaxBytes $true
        Errors = New-WdCapacityDrain $process.StandardError.BaseStream 0 $false
        Deadline = [DateTime]::UtcNow.AddSeconds($script:WdCapacityReaderTimeoutSeconds)
    }
    $script:WdCapacityLiveReader = $pending
    try { $process.StandardInput.Close() } catch { }
    return $pending
}

function Stop-WdConversationCapacityReader {
    # Ends and releases a reader child; also called when the viewer itself ends, so the viewer
    # never leaves a reader behind.
    param($Pending)
    if ($null -eq $Pending) { return }
    try { if (-not $Pending.Process.HasExited) { $Pending.Process.Kill() } } catch { }
    try { [void]$Pending.Process.WaitForExit(2000) } catch { }
    try { $Pending.Process.Dispose() } catch { }
    if ([object]::ReferenceEquals($script:WdCapacityLiveReader, $Pending)) { $script:WdCapacityLiveReader = $null }
}

function Complete-WdConversationCapacityReader {
    # $null while the reader still runs inside its time; otherwise the result, and the child is gone.
    param($Pending)
    $fail = { param([string] $Reason) Stop-WdConversationCapacityReader $Pending; [pscustomobject]@{ Document = $null; Reason = $Reason } }
    Step-WdCapacityDrain $Pending.Output
    Step-WdCapacityDrain $Pending.Errors
    if ($Pending.Output.Over) { return & $fail 'document too large' }
    if (-not ($Pending.Process.HasExited -and $Pending.Output.Done -and $Pending.Errors.Done)) {
        if ([DateTime]::UtcNow -lt $Pending.Deadline) { return $null }
        return & $fail 'reader timed out'
    }
    $code = $Pending.Process.ExitCode
    Stop-WdConversationCapacityReader $Pending
    if ($code -ne 0) { return [pscustomobject]@{ Document = $null; Reason = "reader exit $code" } }
    try {
        $text = [Text.UTF8Encoding]::new($false, $true).GetString($Pending.Output.Buffer, 0, $Pending.Output.Count)
    } catch { return [pscustomobject]@{ Document = $null; Reason = 'document unreadable' } }
    return ConvertFrom-WdConversationCapacityText $text
}

function Read-WdConversationCapacityDocument {
    # Returns the parsed document, or $null and a short reason. Bounded, shared read; no writes.
    param([string] $Path)
    $fail = { param([string] $Reason) [pscustomobject]@{ Document = $null; Reason = $Reason } }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return & $fail 'document missing' }
    try {
        $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read,
            [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
        try {
            if ($stream.Length -gt $script:WdCapacityMaxBytes) { return & $fail 'document too large' }
            $bytes = [byte[]]::new([int]$stream.Length)
            $read = 0
            while ($read -lt $bytes.Length) {
                $count = $stream.Read($bytes, $read, $bytes.Length - $read)
                if ($count -le 0) { break }
                $read += $count
            }
        } finally { $stream.Dispose() }
        $text = [Text.UTF8Encoding]::new($false, $true).GetString($bytes, 0, $read)
    } catch { return & $fail 'document unreadable' }
    return ConvertFrom-WdConversationCapacityText $text
}

function Format-WdCapacityValue {
    param($Value)
    if ($null -eq $Value) { return '?' }
    $text = ConvertTo-WdConversationText ([string]$Value) 64
    if ([string]::IsNullOrWhiteSpace($text) -or $text -ceq 'unknown') { return '?' }
    return $text
}

function Format-WdCapacityPercent {
    param($Value)
    if ($null -eq $Value -or $Value -is [string] -or $Value -is [bool]) { return '?' }
    try { $number = [double]$Value } catch { return '?' }
    if ([double]::IsNaN($number) -or [double]::IsInfinity($number)) { return '?' }
    return ('{0:0}%' -f $number)
}

function ConvertTo-WdCapacityUtc {
    # A JSON date-time string. PowerShell 7 turns such strings into DateTime while parsing; that
    # value is taken as it is. Anything else (number, bool, object, free text) is not a time.
    param($Value)
    if ($Value -is [DateTime]) { return $Value.ToUniversalTime() }
    if ($Value -is [DateTimeOffset]) { return $Value.UtcDateTime }
    if (-not ($Value -is [string])) { return $null }
    $parsed = [DateTimeOffset]::MinValue
    if ([DateTimeOffset]::TryParse([string]$Value, [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal, [ref]$parsed)) { return $parsed.UtcDateTime }
    return $null
}

function Get-WdCapacityMember {
    param($Object, [string] $Name)
    if ($null -eq $Object -or $Object -is [string] -or $Object -is [ValueType]) { return $null }
    $member = $Object.PSObject.Properties[$Name]
    if ($null -eq $member) { return $null }
    return $member.Value
}

function Format-WdCapacityFreshness {
    param($Value)
    $text = Format-WdCapacityValue $Value
    if ($text -ceq 'fresh') { return '' }
    if ($text -ceq 'stale') { return ' STALE' }
    return ' ?fresh'
}

function Format-WdCapacityProfile {
    param($Lane, [DateTime] $DocumentUtc)
    $effective = Get-WdCapacityMember $Lane 'effective'
    $model = Format-WdCapacityValue (Get-WdCapacityMember $effective 'model')
    $effort = Format-WdCapacityValue (Get-WdCapacityMember $effective 'effort')
    $fresh = Format-WdCapacityFreshness (Get-WdCapacityMember $effective 'freshness')
    $current = "model=$model effort=$effort$fresh"
    if ($model -cne '?' -or $effort -cne '?') { return $current }

    $previous = Get-WdCapacityMember $Lane 'read_back'
    $description = 'last read STALE'
    if ((Get-WdCapacityMember $previous 'freshness') -cne 'stale') {
        $previous = Get-WdCapacityMember $Lane 'requested'
        if ((Get-WdCapacityMember $previous 'source') -cne 'agy:selected_model_override') { return $current }
        $description = 'requested' + (Format-WdCapacityFreshness (Get-WdCapacityMember $previous 'freshness'))
    }
    $stamp = ConvertTo-WdCapacityUtc (Get-WdCapacityMember $previous 'observed_at')
    $model = Format-WdCapacityValue (Get-WdCapacityMember $previous 'model')
    $effort = Format-WdCapacityValue (Get-WdCapacityMember $previous 'effort')
    if ($null -eq $stamp -or $stamp -gt $DocumentUtc -or ($model -ceq '?' -and $effort -ceq '?')) { return $current }
    $when = $stamp.ToString("yyyy-MM-dd HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture)
    return "$description model=$model effort=$effort at $when | current=?"
}

function Get-WdConversationCapacityLines {
    # $Now = MinValue leaves ages out, so a plain stream reprints only when the content changes.
    param($Result, [DateTime] $Now = [DateTime]::MinValue)
    if ($null -eq $Result.Document) {
        return @([pscustomobject]@{ Color = 'Yellow'
            Text = "CAPACITY unavailable: $($Result.Reason) | read-only view, nothing waits on it" })
    }
    $document = $Result.Document
    $lanes = @(Get-WdCapacityMember $document 'lanes')
    $pools = @(Get-WdCapacityMember $document 'pools')
    $observed = ConvertTo-WdCapacityUtc (Get-WdCapacityMember $document 'observed_at')
    $age = Format-WdConversationAge $observed $Now
    $when = (Format-WdConversationClock $observed) + $(if ($age) { " ($age ago)" } else { '' })
    $lines = [Collections.Generic.List[object]]::new()
    $lines.Add([pscustomobject]@{ Color = 'Cyan'
        Text = "CAPACITY lanes=$($lanes.Count) pools=$($pools.Count) | observed $when | advisory, starts nothing" })
    foreach ($lane in $lanes) {
        $name = Format-WdCapacityValue (Get-WdCapacityMember $lane 'lane')
        $mapping = Format-WdCapacityValue (Get-WdCapacityMember $lane 'mapping_source')
        $pool = if ($mapping -ceq 'conflict') { 'CONFLICT' } else { Format-WdCapacityValue (Get-WdCapacityMember $lane 'pool_ref') }
        $profileText = Format-WdCapacityProfile $lane $observed
        $auth = Format-WdCapacityValue (Get-WdCapacityMember $lane 'auth_state')
        $activity = Format-WdCapacityValue (Get-WdCapacityMember $lane 'activity_state')
        $color = if ($mapping -ceq 'conflict' -or $auth -ceq 'unauthenticated') { 'Yellow' } else { 'Gray' }
        $lines.Add([pscustomobject]@{ Color = $color
            Text = "  $name pool=$pool $profileText auth=$auth $activity" })
    }
    foreach ($pool in $pools) {
        $name = Format-WdCapacityValue (Get-WdCapacityMember $pool 'pool_ref')
        $provider = Format-WdCapacityValue (Get-WdCapacityMember $pool 'provider')
        $members = @(Get-WdCapacityMember $pool 'lanes').Count
        $external = Get-WdCapacityMember $pool 'external_use'
        $shared = if ($external -is [bool]) { if ($external) { 'shared with operator' } else { 'swarm only' } } else { 'use ?' }
        $mapping = Format-WdCapacityValue (Get-WdCapacityMember $pool 'mapping_source')
        $parts = [Collections.Generic.List[string]]::new()
        $low = $false; $stale = $false
        foreach ($window in @(Get-WdCapacityMember $pool 'windows')) {
            $label = Format-WdCapacityValue (Get-WdCapacityMember $window 'name')
            $used = Format-WdCapacityPercent (Get-WdCapacityMember $window 'used_percent')
            $left = Format-WdCapacityPercent (Get-WdCapacityMember $window 'remaining_percent')
            $reset = Format-WdConversationClock (ConvertTo-WdCapacityUtc (Get-WdCapacityMember $window 'resets_at_utc'))
            $freshness = Format-WdCapacityFreshness (Get-WdCapacityMember $window 'freshness')
            if ($freshness) { $stale = $true }
            $remaining = Get-WdCapacityMember $window 'remaining_percent'
            if ($remaining -is [ValueType] -and -not ($remaining -is [bool]) -and [double]$remaining -le 15) { $low = $true }
            $parts.Add("$label used $used left $left reset $reset$freshness")
        }
        $windows = if ($parts.Count) { $parts -join ' | ' }
            elseif ((Get-WdCapacityMember $pool 'reason') -ceq 'executable_pin_unavailable') { 'windows ? (executable pin unavailable)' }
            elseif ((Get-WdCapacityMember $pool 'reason') -ceq 'plan_read_failed') { 'windows ? (plan read failed)' }
            else { 'windows ?' }
        $conflict = if ($mapping -ceq 'conflict') { ' CONFLICT' } else { '' }
        $color = if ($conflict -or $low) { 'Yellow' } elseif ($stale -or -not $parts.Count) { 'DarkGray' } else { 'Gray' }
        $lines.Add([pscustomobject]@{ Color = $color
            Text = "  $name ($provider, $members lanes, $shared$conflict): $windows" })
    }
    return $lines.ToArray()
}

function Update-WdConversationCapacity {
    param($Capacity, [DateTime] $Now)
    if (-not $Capacity.Enabled) { return }
    $result = $null
    if ($null -ne $Capacity.Pending) {
        $result = Complete-WdConversationCapacityReader $Capacity.Pending
        if ($null -eq $result) { return }
        $Capacity.Pending = $null
    } else {
        if ($Now -lt $Capacity.NextUtc) { return }
        $Capacity.NextUtc = $Now.AddSeconds($script:WdCapacityRefreshSeconds)
        if (-not [string]::IsNullOrWhiteSpace($Capacity.Path)) {
            $result = Read-WdConversationCapacityDocument $Capacity.Path
        } else {
            $verified = Resolve-WdConversationCapacityReader $Capacity.ReaderPath
            if ($null -eq $verified) {
                $result = [pscustomobject]@{ Document = $null; Reason = 'reader not verified' }
            } else {
                try { $Capacity.Pending = Start-WdConversationCapacityReader $verified; return }
                catch { $result = [pscustomobject]@{ Document = $null; Reason = 'reader could not start' } }
            }
        }
    }
    $Capacity | Add-Member -Force -NotePropertyName Result -NotePropertyValue $result
    $Capacity.Lines = @(Get-WdConversationCapacityLines $result)
    $Capacity.Text = ($Capacity.Lines | ForEach-Object { $_.Text }) -join "`n"
}

function New-WdConversationView {
    $interactive = $false
    if (-not $PlainText) {
        try {
            $interactive = $Host.Name -eq 'ConsoleHost' -and
                -not [Console]::IsOutputRedirected -and -not [Console]::IsInputRedirected
        } catch { $interactive = $false }
    }
    $registry = Get-WdConversationIdentityRegistry
    [pscustomobject]@{
        Interactive = $interactive; Paused = $false; Quit = $false; QuitAsked = $null; QuitTurn = [long]-1; Turn = [long]0
        Agent = $AgentFilter; Kind = $TypeFilter
        Counts = @{ rows=[long]0; visible=[long]0; hb=[long]0; wake=[long]0; ack=[long]0; filter=[long]0; skipped=[long]0 }
        Lag = $null; Reader = 'unknown'; Reason = ''; Diagnostic = ''; DiagnosticColor = 'Gray'
        Entries = [Collections.Generic.List[object]]::new()
        RecentObjections = [Collections.Generic.Queue[object]]::new()
        Frame = @(); Geometry = ''; Controls = $interactive
        # A plain stream prints the strip only once something waits.
        ForYou = New-WdConversationForYou $registry
        ActionLog = New-WdConversationActionLog $registry; ShowActions = $true
        ForYouText = 'FOR YOU 0 | from decision rows only'
        Wake = New-WdConversationWake $WakeFleetPath $WakeWorkPath
        Capacity = New-WdConversationCapacity $CapacityViewPath $CapacityReaderPath
    }
}

function Get-WdConversationSummary {
    param($View)
    $mode = if ($View.Paused) { 'PAUSED' } else { 'FOLLOW' }
    $lag = if ($View.Paused -or $null -eq $View.Lag) { 'unknown' } else { "$($View.Lag)B" }
    $c = $View.Counts
    "WD BRIDGE | $mode | READ-ONLY no authority | lag=$lag | rows=$($c.rows) visible=$($c.visible) hidden: hb=$($c.hb) wake=$($c.wake) ack=$($c.ack) filter=$($c.filter) skipped=$($c.skipped)"
}

function Add-WdConversationLine {
    param($View, [string] $Text, [string] $Color = 'Gray')
    if ($View.Interactive) {
        Add-WdConversationEntry $View ([pscustomobject]@{ Text=$Text; Color=$Color; AlwaysVisible=$true })
    } else { Write-WdConversationHostLine $Text $Color }
}

function Add-WdConversationEntry {
    param($View, $Entry, [switch] $Objection)
    $View.Entries.Add($Entry)
    if ($Objection) {
        $View.RecentObjections.Enqueue($Entry)
        if ($View.RecentObjections.Count -gt 10) { [void]$View.RecentObjections.Dequeue() }
    }
    if ($View.Entries.Count -gt 200) {
        # Keep the latest ten objections within the same chronological history.
        $oldest = 0
        while ($View.RecentObjections.Contains($View.Entries[$oldest])) { $oldest++ }
        $View.Entries.RemoveAt($oldest)
    }
}

function Test-WdConversationEntryVisible {
    param($View, $Entry)
    return $Entry.AlwaysVisible -or (
        (-not $View.Agent -or $Entry.Agent -ceq $View.Agent) -and
        (-not $View.Kind -or $Entry.Kind -ceq $View.Kind))
}

function Get-WdConversationKey {
    if ([Console]::KeyAvailable) { return [string][Console]::ReadKey($true).Key }
    return ''
}

function Test-WdConversationKeyWaiting {
    return [Console]::KeyAvailable
}

function Wait-WdConversationPoll {
    param($View, [int] $Milliseconds)
    # While the quit question is on the screen the keyboard is looked at every 100 ms, so an
    # answer is taken within its five seconds under any poll interval. A waiting key ends the
    # wait early, and the time not waited is returned: the loop takes the key in a turn that
    # reads no log and waits the rest, so the log is read at the configured interval as before.
    # With no question on the screen the wait is one sleep.
    $left = $Milliseconds
    while ($left -gt 100 -and $View.Controls -and (Test-WdConversationQuitAsked $View.QuitAsked)) {
        Start-Sleep -Milliseconds 100 | Out-Null
        $left -= 100
        $waiting = $false
        try { $waiting = [bool](Test-WdConversationKeyWaiting) } catch { $waiting = $false }
        if ($waiting) { return $left }
    }
    if ($left -gt 0) { Start-Sleep -Milliseconds $left | Out-Null }
    return 0
}

function Test-WdConversationQuitAsked {
    param($Asked)
    if ($null -eq $Asked) { return $false }
    $age = ([DateTime]::UtcNow - [DateTime]$Asked).TotalSeconds
    return $age -ge 0 -and $age -lt 5
}

function Update-WdConversationControl {
    param($View, [string] $Key)
    # The window closes when the viewer ends, so one stray key must not end it: Q only asks,
    # and Y closes, within five seconds and only in a later turn of the loop than the Q, so the
    # question has been drawn before any answer counts. Any other key withdraws the question.
    # Keys that arrive together (a Q kept down, pasted text, a full input buffer) never close:
    # the loop withdraws the question when a turn ends with input still unread.
    $asked = $View.QuitAsked
    $View.QuitAsked = $null
    switch ($Key) {
        'P' { $View.Paused = -not $View.Paused }
        'Spacebar' { $View.Paused = -not $View.Paused }
        'Q' { $View.QuitAsked = [DateTime]::UtcNow; $View.QuitTurn = $View.Turn }
        'Y' { if ((Test-WdConversationQuitAsked $asked) -and $View.Turn -gt $View.QuitTurn) { $View.Quit = $true } }
        'L' { $View.ShowActions = -not $View.ShowActions }
        'A' {
            $agents = @('', 'codex-lead-1', 'codex-tools-1', 'claude-rco-1', 'claude-rco-2', 'claude-rco-3', 'fable-5', 'grok-scout-1', 'grok-build-1', 'gemini-build-1')
            $View.Agent = $agents[([array]::IndexOf($agents, $View.Agent) + 1) % $agents.Count]
        }
        'T' {
            $kinds = @('', 'message', 'finding', 'decision', 'test', 'blocked', 'handoff', 'done')
            $View.Kind = $kinds[([array]::IndexOf($kinds, $View.Kind) + 1) % $kinds.Count]
        }
    }
}

function ConvertTo-WdConversationCellText {
    param([string] $Text, [int] $Width)
    if ($Width -le 0) { return '' }
    # Host cell widths, not UTF-16 string length, prevent wide glyph wrapping.
    $result = [Text.StringBuilder]::new()
    $cells = 0
    $clipped = $Host.UI.RawUI.LengthInBufferCells($Text) -gt $Width
    $capacity = if ($clipped) { $Width - 1 } else { $Width }
    $elements = [Globalization.StringInfo]::GetTextElementEnumerator($Text)
    while ($elements.MoveNext()) {
        $element = [string]$elements.Current
        $size = [Math]::Max(1, $Host.UI.RawUI.LengthInBufferCells($element))
        if ($cells + $size -gt $capacity) { break }
        [void]$result.Append($element)
        $cells += $size
    }
    $suffix = if ($clipped) { '>' } else { '' }
    return $result.ToString() + (' ' * [Math]::Max(0, $capacity - $cells)) + $suffix
}

function Write-WdConversationScreenLine {
    param([int] $Y, [string] $Text, [string] $Color, [int] $Width, [int] $X = 0)
    $savedColor = [Console]::ForegroundColor
    $resolved = Resolve-WdConversationColor $Color
    try {
        [Console]::SetCursorPosition($X, $Y)
        [Console]::ForegroundColor = [ConsoleColor]$resolved.Name
        $cells = ConvertTo-WdConversationCellText $Text $Width
        if ($null -ne $resolved.Shade) {
            # The sequences take no cells, so the line keeps its width.
            $escape = [char]27
            $cells = "$escape[38;2;$($resolved.Shade -join ';')m$cells$escape[39m"
        }
        [Console]::Write($cells)
    } finally { [Console]::ForegroundColor = $savedColor }
}

function Get-WdConversationGeometry {
    $left = [Console]::WindowLeft
    [pscustomobject]@{
        Left = $left; Top = [Console]::WindowTop
        Width = [Math]::Min([Console]::WindowWidth, [Console]::BufferWidth - $left) - 1
        Height = [Math]::Min([Console]::WindowHeight, 60) - 1
    }
}

function Show-WdConversationFrame {
    param($View)
    if (-not $View.Interactive) { return }
    try {
        $viewport = Get-WdConversationGeometry
        $width = $viewport.Width
        $height = $viewport.Height
        $top = $viewport.Top
        $left = $viewport.Left
        if ($width -lt 20 -or $height -lt 6) { throw 'terminal too small' }
        $geometry = "$width/$height/$top/$left"
        $summary = Get-WdConversationSummary $View
        $split = $summary.IndexOf(' | rows=')
        $agent = if ($View.Agent) { ConvertTo-WdConversationText $View.Agent 128 } else { 'ALL' }
        $kind = if ($View.Kind) { ConvertTo-WdConversationText $View.Kind 128 } else { 'ALL' }
        $frame = [Collections.Generic.List[object]]::new()
        $frame.Add([pscustomobject]@{ Text=$summary.Substring(0, $split); Color='Cyan' })
        $frame.Add([pscustomobject]@{ Text=$summary.Substring($split + 3); Color='Gray' })
        $keys = if (-not $View.Controls) { 'keyboard unavailable' }
            elseif (Test-WdConversationQuitAsked $View.QuitAsked) { 'Y within 5 s CLOSES this window, any other key keeps it open' }
            else { 'P pause A sender T type L log Q then Y quit' }
        $frame.Add([pscustomobject]@{ Text="agent=$agent type=$kind | $keys | counts=read observations, not work"; Color='Gray' })
        $reason = ConvertTo-WdConversationText "$($View.Reader)/$($View.Reason) $($View.Diagnostic)" 500
        $frame.Add([pscustomobject]@{ Text=$reason; Color=$View.DiagnosticColor })
        $strip = @(Get-WdConversationForYouLines $View.ForYou ([DateTime]::UtcNow))
        foreach ($line in @($strip | Select-Object -First ($height - 5))) { $frame.Add($line) }
        if ($View.Wake.Enabled -and $View.Wake.Text -and $frame.Count -lt $height - 1) {
            $frame.Add([pscustomobject]@{ Text = $View.Wake.Text; Color = $View.Wake.Color })
        }
        if ($View.Capacity.Enabled -and $View.Capacity.PSObject.Properties['Result']) {
            # Drawn whole or as one line, and never more rows than the stream keeps below it.
            $capacity = @(Get-WdConversationCapacityLines $View.Capacity.Result ([DateTime]::UtcNow))
            $free = $height - $frame.Count
            if ($free - $capacity.Count -ge $capacity.Count) {
                foreach ($line in $capacity) { $frame.Add($line) }
            } elseif ($free -gt 2) {
                $frame.Add([pscustomobject]@{ Color = 'DarkGray'
                    Text = 'CAPACITY hidden: the window is too short for both the capacity rows and the stream' })
            }
        }
        if ($View.ShowActions) {
            # The action log is drawn whole or not at all, and never takes more rows than the
            # conversation keeps below it: on a short window the stream wins. While the stream
            # still keeps that many rows, one line says the log is hidden and why.
            $actions = @(Get-WdConversationActionLines $View.ActionLog ([DateTime]::UtcNow))
            $free = $height - $frame.Count
            if ($free - $actions.Count -ge $actions.Count) {
                foreach ($line in $actions) { $frame.Add($line) }
            } elseif ($free - 1 -ge $actions.Count) {
                $frame.Add([pscustomobject]@{ Color = 'DarkGray'
                    Text = 'ACTIONS hidden: the window is too short for both the log and the stream' })
            }
        }
        $take = $height - $frame.Count
        $visible = @($View.Entries | Where-Object { Test-WdConversationEntryVisible $View $_ })
        $start = [Math]::Max(0, $visible.Count - $take)
        for ($i = $start; $i -lt $visible.Count; $i++) { $frame.Add($visible[$i]) }
        while ($frame.Count -lt $height) { $frame.Add([pscustomobject]@{ Text=''; Color='Gray' }) }
        for ($i = 0; $i -lt $frame.Count; $i++) {
            $line = $frame[$i]
            if ($geometry -cne $View.Geometry -or $i -ge $View.Frame.Count -or
                $line.Text -cne $View.Frame[$i].Text -or $line.Color -cne $View.Frame[$i].Color) {
                Write-WdConversationScreenLine -X $left -Y ($top + $i) -Text $line.Text -Color $line.Color -Width $width
            }
        }
        $View.Frame = @($frame.ToArray())
        $View.Geometry = $geometry
    } catch {
        # An unsupported/resized-away console is a visible, one-way fallback.
        $View.Interactive = $false
        $View.Controls = $false
        $View.Paused = $false
        Write-WdConversationHostLine '[viewer] Interactive display unavailable; continuing plain stream without keyboard controls.' 'Yellow'
        foreach ($line in $View.Entries) {
            if (Test-WdConversationEntryVisible $View $line) { Write-WdConversationHostLine $line.Text $line.Color }
        }
        $View.Entries.Clear()
        $View.RecentObjections.Clear()
    }
}

function Resolve-WdConversationReader {
    param([string] $Requested)
    if ($Requested) {
        $candidate = [IO.Path]::GetFullPath($Requested)
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            throw 'conversation reader is unavailable'
        }
        return $candidate
    }
    # The source copy is a fallback only in a source tree; from an installed bundle three folders
    # up is outside the bundle, and a reader found there is not ours.
    $candidates = @((Join-Path $PSScriptRoot 'tools-bootstrap/.agent-bridge/bin/BridgeIncrementalReader.ps1'))
    $sourceRoot = Get-WdConversationSourceRoot
    if ($sourceRoot) { $candidates += (Join-Path $sourceRoot '.agent-bridge/bin/BridgeIncrementalReader.ps1') }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    throw 'conversation reader is unavailable; supply -ReaderPath'
}

function Invoke-WdConversationLoop {
    param([string] $EventsPath, [int] $Tail, [int] $PollMs, [int] $Iterations)
    $cursor = $null
    $skipInitial = $Tail -eq 0
    $replayRows = [Math]::Max(1, $Tail)
    $lastDiagnostic = ''
    $iteration = 0
    $owed = 0
    $view = New-WdConversationView
    Add-WdConversationLine $view "[viewer] Bounded context: last $Tail physical rows; then new discussion. Heartbeat/liveness, wake and message receipts/ACK hidden. No task authority. Counts are sampled read observations, including replay; not unique events or productive work."
    while ($Iterations -eq 0 -or $iteration -lt $Iterations) {
        $iteration++
        # Every turn ends with a drawn frame; the quit question counts answers by turn.
        $view.Turn = $iteration
        if ($view.Controls) {
            try {
                $drained = $false
                for ($keyCount = 0; $keyCount -lt 16; $keyCount++) {
                    $key = Get-WdConversationKey
                    if (-not $key) { $drained = $true; break }
                    Update-WdConversationControl $view $key
                }
                # The quit question stands only when the input was empty behind it. With the
                # key budget of this turn used up, keys queued before the question was drawn
                # may follow in the next turn, and none of them may answer it.
                if (-not $drained) { $view.QuitAsked = $null }
            } catch {
                $view.Controls = $false
                $view.Paused = $false
                Add-WdConversationLine $view '[viewer] Keyboard unavailable; continuing FOLLOW without controls.' 'Yellow'
            }
        }
        if ($view.Quit) { break }
        # A turn that only takes keys: the viewer is paused, or a key ended the last wait early
        # and the rest of the poll interval is still owed before the log is read again.
        Update-WdConversationWake $view.Wake ([DateTime]::UtcNow)
        Update-WdConversationCapacity $view.Capacity ([DateTime]::UtcNow)
        if (-not $view.Interactive -and $view.Capacity.Enabled -and $view.Capacity.Text -cne $view.Capacity.PrintedText) {
            foreach ($line in $view.Capacity.Lines) { Write-WdConversationHostLine $line.Text $line.Color }
            $view.Capacity.PrintedText = $view.Capacity.Text
        }
        if (-not $view.Interactive -and $view.Wake.Enabled -and $view.Wake.Mark -cne $view.Wake.PrintedMark) {
            Write-WdConversationHostLine $view.Wake.Text $view.Wake.Color
            $view.Wake.PrintedMark = $view.Wake.Mark
        }
        if ($view.Paused -or $owed -gt 0) {
            Show-WdConversationFrame $view
            $wait = if ($owed -gt 0) { $owed } else { $PollMs }
            $owed = 0
            if ($Iterations -eq 0 -or $iteration -lt $Iterations) { $owed = Wait-WdConversationPoll $view $wait }
            continue
        }
        try {
            $result = if ($null -eq $cursor) {
                Read-BridgeEventTail -Path $EventsPath -MaxLines $replayRows -MaxBytes 4194304
            } else {
                Read-BridgeEventDelta -Path $EventsPath -Cursor $cursor -MaxRows 200 -MaxBytes 4194304
            }
            $diagnostic = ''
            $diagnosticColor = 'Yellow'
            $view.Reader = [string]$result.status
            $view.Reason = [string]$result.reason
            $view.Lag = $null
            if ($result.status -in @('OK', 'IDLE')) {
                foreach ($row in @($result.rows)) {
                    $view.Counts.rows++
                    # Before skip and filters: the strip shows what waits for him under any view.
                    Update-WdConversationForYou $view.ForYou $row
                    Update-WdConversationActionLog $view.ActionLog $row
                    if ($skipInitial) { $view.Counts.skipped++; continue }
                    $hidden = Get-WdConversationSuppression $row
                    if ($hidden) { $view.Counts[$hidden]++; continue }
                    $line = Format-WdConversationEvent $row
                    if ($view.Interactive) {
                        $line.Text = $line.ScreenText
                        Add-WdConversationEntry $view $line -Objection:$line.AlwaysVisible
                    }
                    if (Test-WdConversationEntryVisible $view $line) {
                        $view.Counts.visible++
                        if (-not $view.Interactive) { Write-WdConversationHostLine $line.Text $line.Color }
                    } else { $view.Counts.filter++ }
                }
                if (-not $view.Interactive) {
                    $strip = @(Get-WdConversationForYouLines $view.ForYou)
                    $stripText = ($strip | ForEach-Object { $_.Text }) -join "`n"
                    if ($stripText -cne $view.ForYouText) {
                        foreach ($line in $strip) { Write-WdConversationHostLine $line.Text $line.Color }
                        $view.ForYouText = $stripText
                    }
                }
                if ($null -ne $result.candidate_cursor) {
                    $cursor = $result.candidate_cursor
                    $skipInitial = $false
                }
                if ($null -ne $result.PSObject.Properties['snapshot_length'] -and $null -ne $cursor -and
                    $result.reason -ne 'log_missing') {
                    $view.Lag = [Math]::Max([long]0, [long]$result.snapshot_length - [long]$cursor.offset)
                }
                if ($result.reason -eq 'log_missing') {
                    $diagnostic = '[viewer] log_missing; waiting for bridge log. No runtime files created.'
                    # A log that was read before and is away now comes back with a bounded replay.
                    if ($null -ne $view.ActionLog.FirstRow) { Set-WdConversationActionGap $view.ActionLog ([DateTime]::UtcNow) }
                    $skipInitial = $false
                    $replayRows = [Math]::Max(40, $Tail)
                } elseif ($result.reason -in @('partial_record', 'no_rows') -and
                          ($null -eq $view.Lag -or $view.Lag -gt 0)) {
                    $diagnostic = '[viewer] No complete new row yet; partial tail retained for next read.'
                } elseif ($null -ne $result.PSObject.Properties['snapshot_length'] -and
                          $null -ne $cursor -and $cursor.offset -lt $result.snapshot_length) {
                    $diagnostic = '[viewer] Remaining bytes or partial tail retained for next bounded read.'
                }
            } elseif ($result.reason -in @('file_identity_changed', 'log_truncated',
                                           'generation_changed', 'generation_configuration_changed')) {
                $diagnostic = "[viewer] $($result.reason); history gap possible. Restarting with bounded context; earlier history may require separate review."
                Set-WdConversationActionGap $view.ActionLog ([DateTime]::UtcNow)
                $cursor = $null
                $skipInitial = $false
                $replayRows = [Math]::Max(40, $Tail)
            } else {
                $diagnostic = "[viewer] $($result.status)/$($result.reason); cursor retained. No events inferred or skipped."
                if ($result.status -eq 'BLOCKED') { $diagnosticColor = 'Red' }
            }
            $diagnostic = ConvertTo-WdConversationText $diagnostic 1000
            $view.Diagnostic = $diagnostic
            $view.DiagnosticColor = $diagnosticColor
            if ($diagnostic -and $diagnostic -cne $lastDiagnostic) {
                Add-WdConversationLine $view $diagnostic $diagnosticColor
            }
            $lastDiagnostic = $diagnostic
        } catch {
            $view.Reader = 'ERROR'
            $view.Reason = 'reader_error'
            $view.Lag = $null
            $view.Diagnostic = 'reader_error; cursor retained. Inspect reader/input; no work inferred.'
            $view.DiagnosticColor = 'Red'
            if ($lastDiagnostic -cne 'reader_error') {
                Add-WdConversationLine $view '[viewer] reader_error; cursor retained. Inspect reader/input; no work inferred.' 'Red'
            }
            $lastDiagnostic = 'reader_error'
        }
        Show-WdConversationFrame $view
        $owed = 0
        if ($Iterations -eq 0 -or $iteration -lt $Iterations) {
            $owed = Wait-WdConversationPoll $view $PollMs
        }
    }
    if ($view.Interactive) { [Console]::WriteLine() }
    Write-WdConversationHostLine (Get-WdConversationSummary $view) 'Gray'
}

function Start-WdBridgeConversation {
    $normalizedRoot = [IO.Path]::GetFullPath($RuntimeRoot).TrimEnd([char[]]@('\', '/'))
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = [BitConverter]::ToString($hasher.ComputeHash(
            [Text.Encoding]::UTF8.GetBytes($normalizedRoot.ToLowerInvariant()))).Replace('-', '')
    } finally { $hasher.Dispose() }
    $mutex = New-Object Threading.Mutex($false, "Local\WD-BridgeConversation-$digest")
    $acquired = $false
    try {
        try { $acquired = $mutex.WaitOne(0) }
        catch [Threading.AbandonedMutexException] { $acquired = $true }
        if (-not $acquired) {
            Write-WdConversationHostLine '[viewer] A bridge conversation viewer is already open for this runtime.' 'Gray'
            return
        }
        try { $Host.UI.RawUI.WindowTitle = 'WD Bridge Conversation' }
        catch { Write-WdConversationHostLine '[viewer] Window title unavailable in this host.' 'Gray' }
        $resolvedReader = Resolve-WdConversationReader $ReaderPath
        . $resolvedReader
        if ($WakeFleetPath) {
            # A guard that is missing or that this window cannot vouch for is not an error of
            # the window: the row then says that the guard is not loaded.
            $resolvedGuard = Resolve-WdConversationWakeGuard $WakeGuardPath
            if ($null -ne $resolvedGuard) { . $resolvedGuard }
        }
        Invoke-WdConversationLoop -EventsPath (Join-Path $normalizedRoot 'shared/events.jsonl') `
            -Tail $InitialTail -PollMs $PollIntervalMs -Iterations $MaxIterations
    } finally {
        Stop-WdConversationCapacityReader $script:WdCapacityLiveReader
        if ($acquired) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

if ($MyInvocation.InvocationName -ne '.') { Start-WdBridgeConversation }
