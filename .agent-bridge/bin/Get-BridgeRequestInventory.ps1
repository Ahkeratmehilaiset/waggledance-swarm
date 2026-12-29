#requires -Version 5.1
<# Read-only, bounded discovery over the complete canonical request log. This
   never decides answer state: resolve an ID with Get-BridgeReplySnapshot.ps1.
   Pages are newest first and bound to a snapshot length; if the log changes,
   restart discovery instead of silently continuing on a different snapshot. #>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidatePattern('^[a-z][a-z0-9_-]{1,32}$')] [string] $Agent,
    [ValidatePattern('^[A-Za-z0-9._:-]{1,128}$')] [string] $SessionId = '',
    [ValidatePattern('^[A-Za-z0-9._:-]{1,128}$')] [string] $RequestId = '',
    [string] $TaskId = '',
    [string] $TsUtc = '',
    [ValidateRange(1,50)] [int] $PageSize = 50,
    [ValidatePattern('^[0-9]+:[0-9]+:[A-F0-9]{16}$')] [string] $Cursor = '',
    [switch] $IncludeRequest,
    [switch] $NoCache,
    # Explicit opt-in: instead of failing, return a typed DIAGNOSTIC partial/unknown receipt that
    # lists every invalid own row THAT THE REPLY INDEX KEEPS (conflicting top-level/payload
    # request_id or author, malformed id or author, conflicting immutable content) with its exact
    # metadata. It is NEVER a complete inventory; the default (no switch) still fails closed on the
    # first such row. LIMIT (pre-existing, shared helpers): an own row whose request_id is false, 0,
    # "", [] or a one-element falsy array is never inventoried, refused or listed by either mode.
    # Read-BridgeReplyIndex keeps a row only when its request_id or in_reply_to_request_id is TRUTHY,
    # so it drops that row unless in_reply_to_request_id is truthy. If it is, the index keeps the row,
    # and the loop below skips it: [] reads as $null there, and Test-BridgeRequestLikeEvent reads any
    # other falsy request_id beside a non-null in_reply_to_request_id as a reply (RCO2 a621 docs nit).
    # Get-BridgeContractField also unrolls a one-element array, so ["x"] reads as "x" in both modes.
    [switch] $DiagnosticPartial
)
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
$root=[string]$env:AGENT_BRIDGE_RUNTIME_ROOT
$pathRoot=if ([string]::IsNullOrWhiteSpace($root)) { '' } else { [IO.Path]::GetPathRoot($root) }
$fullyQualified=if ([IO.Path]::DirectorySeparatorChar -eq '\') {
    $pathRoot -match '^[A-Za-z]:[\\/]$' -or $pathRoot -match '^\\\\[^\\]+\\[^\\]+[\\/]?$'
} else { $pathRoot -ceq '/' }
if (-not $fullyQualified) {
    throw 'AGENT_BRIDGE_RUNTIME_ROOT must be an explicit nonblank absolute path'
}
. (Join-Path $PSScriptRoot 'BridgeIncrementalReader.ps1')
. (Join-Path $PSScriptRoot 'BridgeEventClassifier.ps1')
. (Join-Path $PSScriptRoot 'BridgeRequestContract.ps1')
. (Join-Path $PSScriptRoot 'BridgeReplyIndex.ps1')
if ($IncludeRequest -and -not ($RequestId -or ($TaskId -and $TsUtc))) {
    throw '-IncludeRequest requires -RequestId or both -TaskId and -TsUtc'
}
$started=[DateTimeOffset]::UtcNow.ToString('o')
# Read failures, partial rows, rotation and prefix changes throw in the index.
$snapshot=Read-BridgeReplyIndex -Path (Join-Path $root 'shared/events.jsonl') `
    -CachePath (Join-Path $root 'shared/cache/reply-index.json') -NoCache:$NoCache
# A cursor is valid only for the same snapshot AND the same exact query. A
# changed filter could otherwise silently skip older matching requests.
$cursorFields=[ordered]@{
    snapshot=$snapshot.candidate_cursor
    prefix_sha256=$snapshot.prefix_sha256
    agent=$Agent; session_id=$SessionId; request_id=$RequestId
    task_id=$TaskId; ts_utc=$TsUtc
    order='first_indexed_position_desc'; page_size=$PageSize
    include_request=[bool]$IncludeRequest
}
# Only the opt-in diagnostic adds a discriminator: a DEFAULT seed, and so every default cursor, stays
# byte-identical to the pre-diagnostic getter, while default and diagnostic cursors never cross.
if ($DiagnosticPartial) { $cursorFields['diagnostic_partial']=$true }
$cursorSeed=$cursorFields | ConvertTo-Json -Depth 8 -Compress
$cursorHasher=[Security.Cryptography.SHA256]::Create()
try {
    $cursorHash=([BitConverter]::ToString($cursorHasher.ComputeHash([Text.Encoding]::UTF8.GetBytes($cursorSeed))) -replace '-','').Substring(0,16)
} finally { $cursorHasher.Dispose() }
$rows=@($snapshot.rows)
$byId=[Collections.Generic.Dictionary[string,object]]::new([StringComparer]::Ordinal)
$order=[Collections.Generic.List[string]]::new()
$foreignIds=[Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
# -DiagnosticPartial only: every invalid OWN request-like row the reply index kept is counted and
# listed, never silently dropped here (a falsy-id row is never listed: see the -DiagnosticPartial LIMIT).
# The list is bounded (at most 50 entries AND 30000 JSON characters, always a prefix in indexed
# order), so the receipt fits the 50000-character page cap with a small enough -PageSize.
$conflicts=[Collections.Generic.List[object]]::new()
$conflictedIds=[Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
$conflictCount=0
$maxConflicts=50
$conflictChars=0
$maxConflictChars=30000
$conflictListClosed=$false
function Get-InventoryFieldText {
    # The raw text of one field (top-level or payload), at most 160 UTF-16 units and never
    # cut inside a surrogate pair, or $null. A non-string value is shown as canonical JSON.
    param($Object, [string] $Name)
    if ($null -eq $Object) { return $null }
    $property=$Object.PSObject.Properties[$Name]
    if ($null -eq $property -or $null -eq $property.Value) { return $null }
    $text=if ($property.Value -is [string]) { $property.Value } else { ConvertTo-BridgeContractJson $property.Value }
    if ($text.Length -gt 160) {
        $text=$text.Substring(0,$(if ([char]::IsHighSurrogate($text[159])) { 159 } else { 160 }))
    }
    return $text
}
function Get-InventoryBindingKind {
    # A BINDING conflict only when BOTH raw sides (top level and payload) are present, non-null and differ
    # in canonical JSON: the Get-BridgeContractField rule, recomputed from the raw event. Anything else is
    # malformed. The returned invalid_binding object is never trusted, because a raw single-sided object
    # value can carry that very property.
    param($Event, [string] $Name, [string] $Conflict, [string] $Malformed)
    $direct=$Event.PSObject.Properties[$Name]
    $payloadProperty=$Event.PSObject.Properties['payload']
    $nested=if ($null -ne $payloadProperty -and $null -ne $payloadProperty.Value) {
        $payloadProperty.Value.PSObject.Properties[$Name]
    } else { $null }
    if ($null -ne $direct -and $null -ne $direct.Value -and $null -ne $nested -and $null -ne $nested.Value -and
        (ConvertTo-BridgeContractJson $direct.Value) -cne (ConvertTo-BridgeContractJson $nested.Value)) {
        return $Conflict
    }
    return $Malformed
}
function Add-InventoryConflict {
    # FirstPosition: for an immutable-content conflict, the indexed position of the first
    # occurrence it conflicts with; $null for a row that is invalid on its own.
    param([int] $Position, $Event, [string] $Kind, $FirstPosition = $null)
    $script:conflictCount++
    if ($script:conflictListClosed) { return }
    $payloadProperty=$Event.PSObject.Properties['payload']
    $payload=if ($null -ne $payloadProperty) { $payloadProperty.Value } else { $null }
    $entry=[pscustomobject][ordered]@{
        indexed_position=$Position; first_indexed_position=$FirstPosition; kind=$Kind
        ts_utc=(Get-InventoryFieldText $Event 'ts_utc'); task_id=(Get-InventoryFieldText $Event 'task_id')
        top_level_request_id=(Get-InventoryFieldText $Event 'request_id')
        payload_request_id=(Get-InventoryFieldText $payload 'request_id')
        top_level_agent=(Get-InventoryFieldText $Event 'agent'); payload_agent=(Get-InventoryFieldText $payload 'agent')
    }
    $size=($entry | ConvertTo-Json -Depth 4 -Compress).Length
    if ($conflicts.Count -ge $maxConflicts -or $script:conflictChars+$size -gt $maxConflictChars) {
        $script:conflictListClosed=$true   # later rows are still counted, never listed out of order
        return
    }
    $script:conflictChars+=$size
    $conflicts.Add($entry)
}
# Reviewed historical immutable-ID conflicts, not an ID-only exemption. Each own codex-lead-1 request ID
# below was published twice with different immutable content (append-only log, so the conflict is
# permanent). A pinned pair is set aside only when EXACTLY its two rows are present, in this order, and
# each row reproduces its full-event reference AND its stored and recomputed request digest. Any third,
# repeated, missing, changed, reordered or foreign row still fails closed. The rows never enter requests,
# sessions, cursors or successor views; no answer is inferred. Default mode only: -DiagnosticPartial
# still lists them as conflicts. A new conflict is never added here without its own review.
$historicalPins=[ordered]@{
    'lead-mind-shared-index-fable-20261031-v2'=@(
        @('24ad958a518d4d0aaac3ffbc8bf30c9fc14e96b9f421bafde2b2a346f7c45db5','3dd19b718f1829753c8cd86aee754eddc2ca8f10924aa590446c91a919123058'),
        @('112488f88756d98430d7eb71c76fdccdec356b063ed10f29954c855230ea7e21','43e076ce3d49dd07ae4b9f76c4828878508e87211fac02430d097bbc0a5b3c45'))
    'lead-postboot-mind-capacity-lens-fix-20261106-v1'=@(
        @('2bac460a4dee943917fc306b1a06a130e9e9a0f0807c1ab6e6e30eca11935f3b','2063b0bc055fc85cbd6c76e8b378e4a4fcbd8c19a50e88501776a2179b331433'),
        @('361260e109e587ba24a53bf4773f05560c9b27a83b3126d658ac8c02d037141d','fccb03c43168abda8170438e172edc0b7e7db22d9b2c83efde7b09dc576ed76d'))
    'lead-mind-cell-age-review-rco2-20261110-v1'=@(
        @('30f6a39fadca963de7e4497900c78df6226f6ad308b27cb504512fe92758e8d7','3d3659f54b1a1a06ff2f228ff797529a51c9a2706b869d7c940bc564d5ab3a35'),
        @('0ce713e5d2a073fe5523f333f3d04d8f2cafad5e77d863d21bf5db83020071ca','f5c3e3ab2f3242dd83adef1d9f866dc28ebd18ebd7a0e6bbbde9bc98c64449d7'))
    'q2052-0841-gemini-build-1'=@(
        @('ee8324528b1e113a83196d2778aa0e1be694990c126f4b08798ff7b1a70b06c9','be850bd34e4ab5b74ced1414d06cbc3a20438050f2d07f9b8ca937870362a713'),
        @('4c4b0c6362b5fc57eb208a9834525706058d9743ea6a3d8e17e8770880954ffd','495960a739c24c8af723c8358b6a9ead7ce3c470fea8a04e8bb7037f7bc30253'))
    'q2052-2314-grok-build-1'=@(
        @('5f3c53194c1fe361bd6c357613cb6b32d8e81c889aa953c11f0ea699d8edc9b5','a7f9b891fbb08462fea3b573346bb490231ad9a4fbc5a26a25a9df7d0c70a34a'),
        @('40b1793a48fc5c14454c39ba4312b9d684fca4894b89f21d7d5e1fa94410698f','6c02cc41cfed0d7f367d33c574736104365c780260db5f9a405baa5355b282e8'))
}
# Request IDs are ordinal: [ordered] keys compare case-insensitively, so membership goes through this set only.
$historicalPinIds=[Collections.Generic.HashSet[string]]::new([string[]]@($historicalPins.Keys),[StringComparer]::Ordinal)
$historicalRows=[ordered]@{}
foreach ($historicalId in $historicalPins.Keys) { $historicalRows[$historicalId]=[Collections.Generic.List[object]]::new() }
$historicalConflicts=[Collections.Generic.List[object]]::new()
# A pinned ID on any request-like row NOT authored by the requester (another agent, or an unattributable
# author) makes that pair unverifiable as exactly two own rows: it is recorded here and refuses below.
$historicalOtherRows=[Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
$historicalActive=(-not $DiagnosticPartial -and $Agent -ceq 'codex-lead-1')
function Add-InventoryHistoricalOtherRow {
    # Records every pinned ID that such a row holds as a string on either RAW request_id side (top level or
    # payload), at any depth. Get-BridgeContractField alone is not enough: it reads a top-level/payload
    # conflict as a non-string invalid_binding object and returns an array as an array, so a pinned ID on
    # one side or inside an array was never recorded and the pair was still set aside. Iterative: a deeply
    # nested value cannot exhaust the call depth.
    param($Event)
    $pending=[Collections.Generic.Stack[object]]::new()
    $direct=$Event.PSObject.Properties['request_id']
    if ($null -ne $direct) { $pending.Push($direct.Value) }
    $payloadProperty=$Event.PSObject.Properties['payload']
    if ($null -ne $payloadProperty -and $null -ne $payloadProperty.Value) {
        $nested=$payloadProperty.Value.PSObject.Properties['request_id']
        if ($null -ne $nested) { $pending.Push($nested.Value) }
    }
    while ($pending.Count -gt 0) {
        $value=$pending.Pop()
        if ($null -eq $value -or $value -is [ValueType]) { continue }
        if ($value -is [string]) {
            if ($historicalPinIds.Contains($value)) { [void]$historicalOtherRows.Add($value) }
            continue
        }
        if ($value -is [Collections.IDictionary]) { foreach ($item in $value.Values) { $pending.Push($item) }; continue }
        if ($value -is [Collections.IEnumerable]) { foreach ($item in $value) { $pending.Push($item) }; continue }
        if ($value -is [pscustomobject]) { foreach ($property in $value.PSObject.Properties) { $pending.Push($property.Value) } }
    }
}
function ConvertTo-InventoryReferenceJson {
    # Event refs use bridge_compact_view.event_id: ordinal keys, UTF-8 JSON,
    # unescaped Unicode/HTML punctuation. The request digest has its separate
    # existing Get-BridgeRequestContent serialization and is checked below.
    param($Value)
    if ($null -eq $Value) { return 'null' }
    if ($Value -is [string]) {
        $text=New-Object Text.StringBuilder
        [void]$text.Append('"')
        foreach ($character in $Value.ToCharArray()) {
            switch ([int]$character) {
                34 { [void]$text.Append('\"'); break }
                92 { [void]$text.Append('\\'); break }
                8 { [void]$text.Append('\b'); break }
                12 { [void]$text.Append('\f'); break }
                10 { [void]$text.Append('\n'); break }
                13 { [void]$text.Append('\r'); break }
                9 { [void]$text.Append('\t'); break }
                default {
                    if ([int]$character -lt 32) { [void]$text.Append(('\u{0:x4}' -f [int]$character)) }
                    else { [void]$text.Append($character) }
                }
            }
        }
        [void]$text.Append('"'); return $text.ToString()
    }
    if ($Value -is [bool]) { return $Value.ToString().ToLowerInvariant() }
    if ($Value -is [int] -or $Value -is [long]) { return $Value.ToString([Globalization.CultureInfo]::InvariantCulture) }
    if ($Value -is [Collections.IDictionary] -or $Value -is [pscustomobject]) {
        # Assign inside each branch: an if-expression yielding an empty array unrolls to $null.
        if ($Value -is [Collections.IDictionary]) { [string[]]$names=@($Value.Keys) }
        else { [string[]]$names=@($Value.PSObject.Properties | ForEach-Object { $_.Name }) }
        [Array]::Sort($names,[StringComparer]::Ordinal)
        $parts=@(foreach ($name in $names) {
            if ($Value -is [Collections.IDictionary]) { $item=$Value[$name] }
            else { $item=$Value.PSObject.Properties[$name].Value }
            (ConvertTo-InventoryReferenceJson $name)+':'+(ConvertTo-InventoryReferenceJson $item)
        })
        return '{'+($parts -join ',')+'}'
    }
    if ($Value -is [Collections.IEnumerable]) {
        return '['+(@(foreach ($item in $Value) { ConvertTo-InventoryReferenceJson $item }) -join ',')+']'
    }
    throw 'Historical conflict reference contains an unsupported value type'
}
for ($position=0; $position -lt $rows.Count; $position++) {
    $event=$rows[$position]
    $id=Get-BridgeContractField $event 'request_id'
    if ($null -eq $id -or -not (Test-BridgeRequestLikeEvent $event)) { continue }
    $author=Get-BridgeContractField $event 'agent'
    if ($author -isnot [string]) {
        # Pre-existing, both modes: under StrictMode, ANY indexed request-like row (of any requester) with no
        # top-level agent and an absent or non-string payload agent throws here on $event.agent (fail-closed,
        # generic). Skipping such an unattributable row instead is an unresolved policy choice.
        if ([string]$event.agent -ceq $Agent) {
            if (-not $DiagnosticPartial) { throw "Malformed request author binding at indexed position $position" }
            Add-InventoryConflict -Position $position -Event $event `
                -Kind (Get-InventoryBindingKind $event 'agent' 'author_binding_conflict' 'malformed_author')
        }
        if ($historicalActive) { Add-InventoryHistoricalOtherRow $event }
        continue
    }
    if ($author -cne $Agent) {
        if ($id -is [string]) { [void]$foreignIds.Add($id) }
        if ($historicalActive) { Add-InventoryHistoricalOtherRow $event }
        continue
    }
    if ($id -isnot [string] -or $id -cnotmatch '^[A-Za-z0-9._:-]{1,128}$') {
        if (-not $DiagnosticPartial) { throw "Malformed request_id at indexed position $position; inventory is incomplete" }
        Add-InventoryConflict -Position $position -Event $event `
            -Kind (Get-InventoryBindingKind $event 'request_id' 'request_id_binding_conflict' 'malformed_request_id')
        continue
    }
    if ($historicalActive -and $historicalPinIds.Contains($id)) {
        $historicalRows[$id].Add([pscustomobject]@{position=$position;event=$event})
        continue   # never enter a request, session, cursor or successor inventory
    }
    if (-not $byId.ContainsKey($id)) {
        $byId[$id]=[pscustomobject]@{first_position=$position;occurrences=1;event=$event}
        $order.Add($id)
        continue
    }
    $first=$byId[$id]
    if ((Get-BridgeRequestContent $event) -cne (Get-BridgeRequestContent $first.event) -or
        (Get-BridgeContractField $event 'request_digest') -cne (Get-BridgeContractField $first.event 'request_digest')) {
        if (-not $DiagnosticPartial) { throw "Conflicting content for immutable request ID $id" }
        Add-InventoryConflict -Position $position -Event $event -Kind 'immutable_id_content_conflict' `
            -FirstPosition $first.first_position
        [void]$conflictedIds.Add($id)   # the id is reported as a conflict, never inventoried as valid
        continue
    }
    $first.occurrences++
}
foreach ($historicalId in $historicalPins.Keys) {
    $found=$historicalRows[$historicalId]
    if ($found.Count -eq 0 -and -not $historicalOtherRows.Contains($historicalId)) { continue }   # pair not in this log
    if ($historicalOtherRows.Contains($historicalId)) {
        throw "Conflicting content for immutable request ID $historicalId; historical pair does not match (row by another author)"
    }
    $pins=$historicalPins[$historicalId]
    # Exact row count first: a byte-identical re-append of one pinned row is a third row, never a match.
    if ($found.Count -ne $pins.Count) {
        throw "Conflicting content for immutable request ID $historicalId; historical pair does not match (row count)"
    }
    for ($index=0; $index -lt $pins.Count; $index++) {
        $event=$found[$index].event
        $ref=(Get-BridgeReplyTextHash (ConvertTo-InventoryReferenceJson $event)).ToLowerInvariant()
        if ($ref -cne $pins[$index][0] -or
            (Get-BridgeContractField $event 'request_digest') -cne $pins[$index][1] -or
            (Get-BridgeReplyTextHash (Get-BridgeRequestContent $event)).ToLowerInvariant() -cne $pins[$index][1]) {
            throw "Conflicting content for immutable request ID $historicalId; historical pair does not match"
        }
        # A set-aside row never enters P1 successor scanning, so a P1 row is never set aside.
        if ($null -ne (Get-BridgeContractField $event 'request_lifecycle')) {
            throw "Conflicting content for immutable request ID $historicalId; historical pair does not match (P1 lifecycle row)"
        }
    }
    $historicalConflicts.Add([pscustomobject][ordered]@{
        kind='known_historical_immutable_id_conflict'; request_id=$historicalId
        event_refs=@($pins | ForEach-Object { $_[0] }); request_digests=@($pins | ForEach-Object { $_[1] })
        indexed_positions=@($found | ForEach-Object { $_.position })
        answer_state='not_evaluated'; authority_effect='none'
    })
}
$setAsideIds=[Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
foreach ($record in $historicalConflicts) { [void]$setAsideIds.Add($record.request_id) }
if ($setAsideIds.Count -gt 0) {
    # P1 lineage onto a row that WAS set aside cannot be evaluated (that row is not inventoried): refuse instead
    # of listing a successor whose predecessor is hidden. Runs over every inventoried row BEFORE the output
    # filters and pagination, so none of them can hide a row that refuses here. Only a row whose predecessor
    # field names a set-aside ID, or is conflicting (top level versus payload) or malformed and so could name
    # one, is classified here: Test-BridgeLifecycleP1 throws on an unknown, malformed or conflicting marker,
    # returns false without a marker (the field is then legacy metadata, as is supersedes_request, and the row
    # stays inventoried) and true for P1, which refuses. Any other row keeps the existing selection behaviour;
    # the full envelope is still validated on every listed P1 row below.
    foreach ($inventoriedId in $order) {
        $inventoriedEvent=$byId[$inventoriedId].event
        $previousId=Get-BridgeContractField $inventoriedEvent 'previous_request_id'
        if ($null -eq $previousId) { continue }
        $wellFormed=($previousId -is [string] -and $previousId -cmatch '^[A-Za-z0-9._:-]{1,128}$')
        if ($wellFormed -and -not $setAsideIds.Contains($previousId)) { continue }
        if (-not (Test-BridgeLifecycleP1 $inventoriedEvent)) { continue }
        if (-not $wellFormed) {
            throw "P1 HOLD: request $inventoriedId has a conflicting or invalid previous_request_id while a historical pair is set aside"
        }
        throw "Request $inventoriedId names set-aside historical request ID $previousId as its P1 predecessor; lineage cannot be evaluated"
    }
}
# -SessionId scopes the OUTPUT only. Every own row of every session went through the binding and
# immutable-content checks above, so a session filter can never hide a conflicting row with the same
# request_id from another session (session_id is part of the immutable content).
$sessionOrder=[Collections.Generic.List[string]]::new()
foreach ($id in $order) {
    if (-not $SessionId -or (Get-BridgeContractField $byId[$id].event 'session_id') -ceq $SessionId) {
        $sessionOrder.Add($id)
    }
}
$folded=@{}
foreach ($id in $sessionOrder) {
    $key=$id.ToLowerInvariant()
    if ($folded.ContainsKey($key)) { $folded[$key]++ } else { $folded[$key]=1 }
}
$cursorPosition=$null
if ($Cursor) {
    $parts=$Cursor.Split(':')
    [long]$length=0; [int]$position=0
    if (-not [long]::TryParse($parts[0],[ref]$length) -or
        -not [int]::TryParse($parts[1],[ref]$position) -or
        $length -ne [long]$snapshot.snapshot_length -or $position -lt 0 -or
        $parts[2] -cne $cursorHash) {
        throw 'Inventory cursor does not match this complete snapshot'
    }
    $cursorPosition=$position
}
$matched=[Collections.Generic.List[object]]::new()
for ($i=$sessionOrder.Count-1; $i -ge 0; $i--) {
    $id=$sessionOrder[$i]; $entry=$byId[$id]; $event=$entry.event
    if ($conflictedIds.Contains($id)) { continue }   # diagnostic only; the default mode threw above
    if ($RequestId -and $id -cne $RequestId) { continue }
    if ($TaskId -and [string]$event.task_id -cne $TaskId) { continue }
    if ($TsUtc -and [string]$event.ts_utc -cne $TsUtc) { continue }
    $matched.Add([pscustomobject]@{request_id=$id;entry=$entry})
}
if ($IncludeRequest -and $matched.Count -ne 1) {
    throw '-IncludeRequest requires exactly one matched request; narrow the exact filters'
}
$eligible=@($matched | Where-Object {
    $null -eq $cursorPosition -or $_.entry.first_position -lt $cursorPosition
})
$selected=@($eligible | Select-Object -First $PageSize)
$requests=@(foreach ($item in $selected) {
    $id=$item.request_id; $entry=$item.entry; $event=$entry.event
    $record=[ordered]@{
        request_id=$id; task_id=$event.task_id; ts_utc=$event.ts_utc
        targets=@(([string]$event.to -split ',') | ForEach-Object {$_.Trim()} | Where-Object {$_})
        first_indexed_position=$entry.first_position; occurrences=$entry.occurrences
        id_also_used_by_other_requester=$foreignIds.Contains($id)
        case_variant_id=($folded[$id.ToLowerInvariant()] -gt 1)
        answer_state='not_evaluated'
    }
    if (Test-BridgeLifecycleP1 $event) {
        Assert-BridgeP1Envelope $event
        foreach ($name in @('request_lifecycle','task_revision','previous_request_id','previous_request_digest',
                'previous_requester','previous_targets','restart_reason',
                'action_required','fyi','artifact')) {
            $value=Get-BridgeContractField $event $name
            if ($null -ne $value) { $record[$name]=$value }
        }
        # Descriptor availability is not file verification or answer authority.
        $record['artifact_verification']='not_evaluated'
        # Separate continuity from answer authority. Never turn this into an
        # answered/approved reply or change exact reply/closure binding.
        $superseders=@(foreach ($successorId in $order) {
            $successorRecord=$byId[$successorId]
            if (-not $conflictedIds.Contains($successorId) -and
                $successorRecord.first_position -gt $entry.first_position -and
                (Test-BridgeP1RestartSuccessor $event $successorRecord.event)) {
                $successorRecord.event
            }
        })
        if ($superseders.Count -gt 1) { throw 'P1 HOLD: conflicting restart successors in inventory' }
        $record['p1_continuity_state']='not_evaluated'
        if ($superseders.Count -eq 1) {
            $record['p1_continuity_state']='superseded_by_restart'
            $record['p1_continuity_superseder']=[pscustomobject]@{
                request_id=(Get-BridgeContractField $superseders[0] 'request_id')
                request_digest=(Get-BridgeContractField $superseders[0] 'request_digest')
            }
        }
    }
    if ($IncludeRequest) { $record['request']=$event }
    [pscustomobject]$record
})
$truncated=$eligible.Count -gt $requests.Count
$nextCursor=$null
if ($truncated) { $nextCursor='{0}:{1}:{2}' -f $snapshot.snapshot_length,$requests[-1].first_indexed_position,$cursorHash }
$output=[pscustomobject]@{
    schema='wd.request-inventory.v2'; requester=$Agent
    runtime_root_source='environment'
    session_id_filter=$(if ($SessionId) {$SessionId} else {$null})
    request_id_filter=$(if ($RequestId) {$RequestId} else {$null})
    task_id_filter=$(if ($TaskId) {$TaskId} else {$null})
    ts_utc_filter=$(if ($TsUtc) {$TsUtc} else {$null})
    read_started_utc=$started;read_completed_utc=[DateTimeOffset]::UtcNow.ToString('o')
    snapshot_cursor=$snapshot.candidate_cursor;snapshot_bytes=$snapshot.snapshot_length
    parsed_rows=$snapshot.parsed_rows;cache_status=$snapshot.cache_status;cache_path=$snapshot.cache_path
    request_count=$sessionOrder.Count;matched_count=$matched.Count;returned_count=$requests.Count
    page_size=$PageSize;truncated=$truncated;next_cursor=$nextCursor;requests=$requests
    case_variant_request_ids=@($requests | Where-Object {$_.case_variant_id} | ForEach-Object {$_.request_id})
    answer_authority='Get-BridgeReplySnapshot.ps1 -RequestId <id> -Requester <requester>'
    note='Discovery only; answer_state never evaluated. HOLD/cancel/finding controls are separate. Re-read after append.'
    authority_effect='none'
}
if (-not $DiagnosticPartial) {
    # Always present in the default v2 output, empty when no pinned pair is in this log, so a consumer
    # that reads requests as complete can always see which reviewed IDs were set aside, never inventoried.
    $output | Add-Member NoteProperty historical_conflicts @($historicalConflicts)
}
if ($DiagnosticPartial) {
    # A DIFFERENT typed schema, so no v2 consumer can mistake it for a complete inventory.
    $diagnostic=[ordered]@{
        schema='wd.request-inventory-diagnostic.v1'; requester=$Agent; diagnostic='explicit_opt_in'
        complete=$false   # NEVER true: conflicting rows are listed, not inventoried
        status=$(if ($conflictCount -gt 0) { 'partial_unknown' } else { 'no_conflict_observed' })
        snapshot_identity=[ordered]@{
            cursor=$snapshot.candidate_cursor; prefix_sha256=$snapshot.prefix_sha256
            bytes=$snapshot.snapshot_length; parsed_rows=$snapshot.parsed_rows
        }
        conflict_count=$conflictCount; conflicts=@($conflicts); conflicts_truncated=($conflictCount -gt $conflicts.Count)
    }
    foreach ($property in $output.PSObject.Properties) {
        if ($property.Name -cnotin @('schema','requester','note')) { $diagnostic[$property.Name]=$property.Value }
    }
    # Only ids that are actually inventoried are counted: a conflicted id is listed, never inventoried.
    $diagnostic['request_count']=@($sessionOrder | Where-Object { -not $conflictedIds.Contains($_) }).Count
    $diagnostic['note']='DIAGNOSTIC ONLY, never a complete inventory: conflicting own rows are listed with exact metadata and excluded; a row whose request_id is falsy is never inventoried, refused or listed; answer_state never evaluated.'
    $output=[pscustomobject]$diagnostic
}
$json=$output | ConvertTo-Json -Depth 64 -Compress
# A pathological single field must fail visibly rather than emit a truncated
# JSON stream that looks complete to a caller or floods a native model turn.
if ($json.Length -gt 50000) { throw 'Inventory page exceeds 50000 characters; use a narrower exact filter or smaller PageSize' }
$json
