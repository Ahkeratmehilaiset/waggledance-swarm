#Requires -Version 5.1
<#
.SYNOPSIS
    Publish operator-visible continuity alerts and coalesce consecutive repeats.

.DESCRIPTION
    Called by the lane relay, under its lifetime-exclusive lock, after it has
    written its durable local continuity alert. Without this helper that alert
    stays in a journal file that no human reads, which is how the 2026-09-28
    22:59Z stall stayed silent for hours.

    The helper publishes ONE bridge event: type=message, status=continuity_alert,
    to=operator. It is never a request or a wake_request, never addressed to a
    paid lane, and carries authority none. The payload is bounded and holds only
    codes and digests, never checkpoint free text, thread ids or identity fields.

    Trust: deployment-manifest.json must hash to the externally anchored value,
    and every manifest entry under tools-bootstrap/.agent-bridge/bin/*.ps1 must
    match before the pinned Write-AgentEvent.ps1 is invoked. There is no
    "latest" pointer.

    Idempotency: a durable per-thread ledger
    <Worktree>\.codex-audit\wd-turn-loop\continuity-alert-v1-<ThreadId>.json
    records a 'submitting' intent before the call and the receipt after it. A new
    Codex thread after a restart gets its own ledger, so it can still publish. A
    repeat of the current incident returns its stored receipt. A published
    incident can reopen after an intervening alert (A, B, A) and consume
    another slot. An uncertain delivery
    (crash, suppressed or unparseable receipt) gives unknown and is never blindly
    retried, so the failure stays visible.

    Coalesce consecutive hold_possible observations with the same verified
    checkpoint apart from the two top-level scheduling timestamps
    (updated_at_utc, next_wakeup_utc), in pretty-printed and in compact text.
    Nested keys and text inside strings are kept. A changed incident after a
    published receipt can reopen. No unseen recovery is inferred.
    Upgrade: an older sender stored a compact checkpoint's incident with its
    timestamps. If the last entry holds exactly that value for the bytes read
    now, the checkpoint is unchanged and the stored status is answered again.
    Nothing in the ledger is rewritten; any changed byte reopens as before.
    Capacity refusals latch a separate per-thread overflow record (observed
    lower bound only, saturating at 2147483647). Missing means unknown.
    dropped_count counts capacity refusals, not incidents: one for each call
    refused at capacity or during the entry size check on a valid ledger,
    excluding an already oversized file rejected on read and
    including the request displaced by the closing notice. The same request
    refused twice counts twice. A call answered from a stored receipt is not a
    refusal and is not counted. The closing notice's ledger entry is written
    before its refusal is counted, so a crash between the two leaves that one
    refusal uncounted; the number can be too low, never too high. A previous
    record with a missing or an extra key is refused and left as it is.
    Capacity: the ledger holds at most 256 entries and 256 KiB, and nothing is
    ever evicted. The last slot is reserved: the alert that would take it is NOT
    sent; instead ONE operator notice with reason alert_ledger_full is sent (key
    per thread), and the result is unknown ledger_full with ledger_full_notice =
    published | queued | uncertain. Further alerts needing a new entry return unknown
    ledger_full with no call. Starting a new ledger is the ADR-reviewed
    maintenance action, never automatic. Before any call, the ledger must be able
    to hold the final entry at its largest size, else unknown ledger_oversized,
    so a publish is never followed by a failed ledger write.

    CheckpointDigest is the lowercase SHA-256 of the checkpoint bytes. When the
    checkpoint is missing or unreadable the caller passes 64 zeros with
    -Reason checkpoint_unavailable; that sentinel and that reason are accepted
    only together. The key then repeats per thread, so an unavailable checkpoint
    is reported once per thread.

    ProgressKey (optional, 64 lowercase hex) is the caller's hash of the stable
    progress fields (task, status, next action, next wake, blockers). For reasons
    other than hold_possible, the alert key uses ProgressKey instead of
    CheckpointDigest, so a heartbeat rewrite that changes only timestamps or
    history reuses the stored receipt while that incident remains the last
    non-notice ledger entry (reopening if another alert intervened). For
    hold_possible, ProgressKey alone does not suppress a new send: the incident
    fingerprint is derived from the verified checkpoint bytes ignoring only the
    two top-level scheduling timestamps (updated_at_utc, next_wakeup_utc), so
    changed checkpoint evidence (including history or other fields), or a
    checkpoint rewritten between the caller's digest and the sender's read so
    verification returns no fingerprint, opens a new entry and spends another
    ledger slot. The payload still carries the real CheckpointDigest. The
    all-zero ProgressKey is accepted only with the unavailable sentinel above.

    Runtime root: AGENT_BRIDGE_RUNTIME_ROOT must name an existing absolute
    directory (else unknown runtime_root_missing, before any intent), and the
    receipt's events_path must be <root>\shared\events.jsonl. Otherwise the
    delivery is uncertain.

    Output: exactly one JSON line (wd.continuity-alert-result.v1) on the success
    stream. status is one of:
      published         canonical durable event
      queued            accepted into the spool only: not yet operator-visible,
                        not completion
      already_reported  this key was already published
      unknown           anything else, with reason_code
    $LASTEXITCODE is set to 0 for published, already_reported and queued, and to
    1 for unknown. The script never calls exit, so a relay that invokes it with
    & stays alive.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Agent,
    [Parameter(Mandatory)] [string] $TaskId,
    [Parameter(Mandatory)] [string] $ThreadId,
    [Parameter(Mandatory)] [string] $Worktree,
    [Parameter(Mandatory)] [string] $Reason,
    [Parameter(Mandatory)] [string] $CheckpointDigest,
    [string] $ProgressKey = '',
    [string] $BundleRoot = '',
    [string] $ExpectedManifestHash = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$LedgerSchema = 'wd.continuity-alert-ledger.v1'
$MaxLedgerBytes = 262144
$MaxLedgerEntries = 256
$BinPrefix = 'tools-bootstrap/.agent-bridge/bin/'
$LedgerFullReason = 'alert_ledger_full'
$MaxEventTsLength = 64
$ResultMarker = 'WD_CONTINUITY_ALERT_RESULT'
$script:AlertResult = $null
$script:HoldUnblanked = $null

# Early returns unwind through a private marker exception, never through exit,
# so the relay host that invoked this script with & stays alive.
function Write-AlertResult {
    param([string] $Status, [string] $AlertKey = '', [hashtable] $Extra = @{})
    $result = [ordered]@{schema = 'wd.continuity-alert-result.v1'; status = $Status; alert_key = $AlertKey}
    foreach ($name in @($Extra.Keys | Sort-Object)) { $result[$name] = $Extra[$name] }
    $script:AlertResult = $result
    throw $ResultMarker
}

function Stop-Unknown {
    param([string] $Code, [string] $AlertKey = '')
    Write-AlertResult -Status 'unknown' -AlertKey $AlertKey -Extra @{reason_code = $Code}
}

function Get-Sha256Hex {
    param([string] $Text)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Text))
        return ([BitConverter]::ToString($bytes)).Replace('-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
}

# .NET hashing, not Get-FileHash: in Windows PowerShell 5.1 that is a script-module
# function which fails to load under a pwsh 7 parent's PSModulePath.
function Get-FileSha256Upper {
    param([string] $Path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
        try { $bytes = $sha.ComputeHash($stream) } finally { $stream.Dispose() }
        return ([BitConverter]::ToString($bytes)).Replace('-', '')
    } finally { $sha.Dispose() }
}

function Test-AbsoluteDirectory {
    param([string] $Path)
    if (-not $Path -or -not [IO.Path]::IsPathRooted($Path)) { return $false }
    # IsPathRooted also accepts drive-relative (C:foo) and root-relative (\foo) forms.
    $full = [IO.Path]::GetFullPath($Path)
    if (-not $full.TrimEnd('\', '/').Equals($Path.TrimEnd('\', '/'), [StringComparison]::OrdinalIgnoreCase)) {
        return $false
    }
    return [IO.Directory]::Exists($Path)
}

function Assert-NoReparsePoint {
    param([string] $Path)
    if ([IO.File]::Exists($Path) -or [IO.Directory]::Exists($Path)) {
        if (([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            Stop-Unknown 'ledger_path_reparse_point'
        }
    }
}

function Write-LedgerAtomic {
    param([string] $Path, $Ledger)
    $json = ConvertTo-Json -InputObject $Ledger -Depth 6 -Compress
    if ([Text.Encoding]::UTF8.GetByteCount($json) -gt $MaxLedgerBytes) { Stop-Unknown 'ledger_oversized' }
    $temp = $Path + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
    $committed = $false
    try {
        [IO.File]::WriteAllText($temp, $json, (New-Object Text.UTF8Encoding($false)))
        # PowerShell turns $null into '' for a string argument; File.Replace needs a real null.
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temp, $Path, [NullString]::Value) }
        else { [IO.File]::Move($temp, $Path) }
        $committed = $true
    } finally {
        if (-not $committed) {
            try { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } } catch {}
        }
    }
}

# A single active episode per thread. Only the relay's hold_possible
# observation may ignore a scheduling-only change. Read one digest-bound
# snapshot and retain every other field (including veto/correction evidence).
# Without this proof use the original progress/checkpoint identity.
function Get-HoldTimestampBlankedText {
    param([string] $Text)
    $out = [Text.StringBuilder]::new()
    $length = $Text.Length
    $index = 0
    $depth = 0
    $inString = $false
    $escaped = $false
    while ($index -lt $length) {
        $char = $Text[$index]
        if ($inString) {
            [void]$out.Append($char)
            if ($escaped) { $escaped = $false }
            elseif ($char -eq '\') { $escaped = $true }
            elseif ($char -eq '"') { $inString = $false }
            $index++
            continue
        }
        if ($char -eq '"') {
            $close = $index + 1
            while ($close -lt $length -and $Text[$close] -ne '"') { $close++ }
            if ($close -ge $length) { [void]$out.Append($Text.Substring($index)); break }
            $name = $Text.Substring($index + 1, $close - $index - 1)
            $cursor = $close + 1
            while ($cursor -lt $length -and [char]::IsWhiteSpace($Text[$cursor])) { $cursor++ }
            $valueAt = $cursor + 1
            while ($valueAt -lt $length -and [char]::IsWhiteSpace($Text[$valueAt])) { $valueAt++ }
            $blank = $false
            $stampName = ($name -ceq 'updated_at_utc' -or $name -ceq 'next_wakeup_utc')
            if ($depth -eq 1 -and $stampName -and $cursor -lt $length -and
                $Text[$cursor] -eq ':' -and $valueAt -lt $length -and $Text[$valueAt] -eq '"') {
                $valueEnd = $valueAt + 1
                while ($valueEnd -lt $length -and $Text[$valueEnd] -ne '"') { $valueEnd++ }
                if ($valueEnd -lt $length) {
                    $value = $Text.Substring($valueAt + 1, $valueEnd - $valueAt - 1)
                    if ($value -cmatch '^[0-9T:Z.+-]+$') {
                        [void]$out.Append($Text.Substring($index, $valueAt - $index))
                        [void]$out.Append('""')
                        $index = $valueEnd + 1
                        $blank = $true
                    }
                }
            }
            if ($blank) { continue }
        }
        if ($char -eq '{') { $depth++ }
        elseif ($char -eq '}' -and $depth -gt 0) { $depth-- }
        elseif ($char -eq '"') { $inString = $true }
        [void]$out.Append($char)
        $index++
    }
    return $out.ToString()
}

function Get-HoldFingerprint {
    $script:HoldUnblanked = $null
    if ($Reason -cne 'hold_possible') { return }
    $path = Join-Path $Worktree '.codex-audit\wd-current-state.json'
    try {
        if ([IO.File]::GetAttributes((Split-Path -Parent $path)) -band [IO.FileAttributes]::ReparsePoint) { return }
        $info = [IO.FileInfo]::new($path)
        if (!$info.Exists -or $info.Length -gt 32768 -or
            ($info.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return }
        $text = [IO.File]::ReadAllText($path, [Text.UTF8Encoding]::new($false, $true))
        if ((Get-Sha256Hex $text) -cne $CheckpointDigest) { return }
        $record = $text | ConvertFrom-Json
        if ($record.schema -cne 'wd.lane-current.v1' -or $record.agent -cne $Agent -or
            $record.task_id -cne $TaskId -or $record.blockers -isnot [array] -or
            $record.bridge_evidence -isnot [array] -or !$record.status -or !$record.next_action) { return }
        # Keep every byte except the two top-level timestamp values. Compact
        # JSON has those keys after '{' or ',' rather than at the start of a
        # line. Nested keys and text inside strings stay as written.
        $stable = Get-HoldTimestampBlankedText $text
        # What an older sender stored for compact text: the same bytes, no blanking.
        $script:HoldUnblanked = Get-Sha256Hex ($Reason + '|' + $text)
        return Get-Sha256Hex ($Reason + '|' + $stable)
    } catch { return }
}

# The relay ledger may have no bytes left. Store only an observed lower
# bound in a separate fixed-size record, under the same exclusive lock.
# No record means unknown. Never replace a malformed record with a fresh one.
function Register-CapacityDrop {
    param([string] $Path)
    Assert-NoReparsePoint $Path
    $schema = 'wd.continuity-alert-overflow.v1'
    $now = [DateTime]::UtcNow.ToString('o')
    $first = $now
    $count = 1
    if ([IO.File]::Exists($Path)) {
        if ([IO.FileInfo]::new($Path).Length -gt 1024) { throw 'overflow_size' }
        $raw = [IO.File]::ReadAllText($Path, [Text.UTF8Encoding]::new($false, $true))
        $options = @{}
        if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) { $options.DateKind = 'String' }
        if (!$raw.TrimStart().StartsWith('{')) { throw 'overflow_shape' }
        $old = $raw | ConvertFrom-Json @options
        # Exactly the seven keys the passive reader accepts; anything else is
        # not this sender's record and is never rewritten into a valid one.
        if ($old -isnot [Management.Automation.PSCustomObject]) { throw 'overflow_shape' }
        $names = @($old.PSObject.Properties | ForEach-Object { $_.Name })
        $allowed = @('schema', 'agent', 'thread_id', 'latched_overflow', 'dropped_count',
            'first_dropped_utc', 'last_dropped_utc')
        if ($names.Count -ne $allowed.Count -or
            @($names | Where-Object { $allowed -cnotcontains $_ }).Count -ne 0) { throw 'overflow_keys' }
        if ($old -is [array] -or $old.schema -cne $schema -or $old.agent -cne $Agent -or
            $old.thread_id -cne $ThreadId -or $old.latched_overflow -isnot [bool] -or
            !$old.latched_overflow -or ($old.dropped_count -isnot [int] -and $old.dropped_count -isnot [long]) -or
            $old.dropped_count -lt 1 -or $old.dropped_count -gt [int]::MaxValue) { throw 'overflow_identity' }
        $first = $old.first_dropped_utc
        $last = $old.last_dropped_utc
        # Older pwsh versions automatically parse ISO dates.
        if ($first -is [DateTime]) { $first = $first.ToUniversalTime().ToString('o') }
        if ($last -is [DateTime]) { $last = $last.ToUniversalTime().ToString('o') }
        foreach ($stamp in $first, $last) {
            if ($stamp -isnot [string] -or !$stamp.EndsWith('Z')) { throw 'overflow_time' }
            [void][DateTime]::ParseExact($stamp, 'o', [Globalization.CultureInfo]::InvariantCulture,
                [Globalization.DateTimeStyles]::RoundtripKind)
        }
        if ($first -cgt $last -or $last -cgt $now) { throw 'overflow_clock' }
        $count = [Math]::Min([long][int]::MaxValue, ([long]$old.dropped_count + 1))
    }
    $state = [ordered]@{schema=$schema; agent=$Agent; thread_id=$ThreadId; latched_overflow=$true
        dropped_count=$count; first_dropped_utc=$first; last_dropped_utc=$now}
    if ([Text.Encoding]::UTF8.GetByteCount((ConvertTo-Json -InputObject $state -Compress)) -gt 1024) {
        throw 'overflow_size'
    }
    Write-LedgerAtomic $Path $state
}

function Stop-Capacity {
    param([string] $Code)
    try { Register-CapacityDrop $overflowPath }
    catch { Stop-Unknown 'overflow_accounting_uncertain' $alertKey }
    Stop-Unknown $Code $alertKey
}

function Invoke-ContinuityAlert {
    # --- parameter validation (codes and digests only; no free text reaches the bridge) ----
    if ($Agent -cnotmatch '^[a-z][a-z0-9_-]{1,32}$') { Stop-Unknown 'invalid_agent' }
    if ($TaskId -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$') { Stop-Unknown 'invalid_task_id' }
    # The thread id names the ledger file: exact lowercase UUID only.
    if ($ThreadId -cnotmatch '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$') {
        Stop-Unknown 'invalid_thread_id'
    }
    if ($Reason -cnotmatch '^[a-z0-9][a-z0-9_.:-]{0,127}$') { Stop-Unknown 'invalid_reason_code' }
    # Reserved for the helper's own last-slot notice; a caller can never spend or forge it.
    if ($Reason -ceq $LedgerFullReason) { Stop-Unknown 'invalid_reason_code' }
    if ($CheckpointDigest -cnotmatch '^[0-9a-f]{64}$') { Stop-Unknown 'invalid_checkpoint_digest' }
    # Missing or unreadable checkpoint: the caller passes the all-zero digest as an explicit
    # "unavailable" sentinel. It is bound both ways to reason checkpoint_unavailable, so a real
    # checkpoint can never be reported as unavailable and a sentinel never looks like a hash.
    $unavailable = ($CheckpointDigest -ceq ('0' * 64))
    if ($unavailable -ne ($Reason -ceq 'checkpoint_unavailable')) { Stop-Unknown 'invalid_checkpoint_sentinel' }
    if (-not (Test-AbsoluteDirectory $Worktree)) { Stop-Unknown 'invalid_worktree' }

    if ($ProgressKey) {
        if ($ProgressKey -cnotmatch '^[0-9a-f]{64}$') { Stop-Unknown 'invalid_progress_key' }
        # The zero key means "no checkpoint to hash" and is bound to the same sentinel.
        if (($ProgressKey -ceq ('0' * 64)) -ne $unavailable) { Stop-Unknown 'invalid_checkpoint_sentinel' }
    }

    # Without ProgressKey the key is unchanged. With it, a separate domain tag keeps the
    # two key spaces apart even if a progress hash ever equals a checkpoint digest.
    if ($ProgressKey) {
        $alertKey = Get-Sha256Hex ($Agent + "`n" + $ThreadId + "`n" + $Reason + "`nprogress`n" + $ProgressKey)
    } else {
        $alertKey = Get-Sha256Hex ($Agent + "`n" + $ThreadId + "`n" + $Reason + "`n" + $CheckpointDigest)
    }

    $bundle = $BundleRoot
    if (-not $bundle) {
        $wrapper = [string]$env:WD_BRIDGE_PYTHON_WRAPPER
        if (-not $wrapper) { Stop-Unknown 'bundle_anchor_missing' $alertKey }
        $bundle = Split-Path -Parent $wrapper
    }
    $expectedHash = $ExpectedManifestHash
    if (-not $expectedHash) { $expectedHash = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH }
    if ($expectedHash -cnotmatch '^[0-9A-Fa-f]{64}$') { Stop-Unknown 'manifest_anchor_missing' $alertKey }
    if (-not (Test-AbsoluteDirectory $bundle)) { Stop-Unknown 'bundle_root_invalid' $alertKey }
    # Without AGENT_BRIDGE_RUNTIME_ROOT the pinned writer falls back to the bundle's own
    # .agent-bridge and still reports canonical: a false "operator informed". Require the
    # caller's root, and bind the receipt's events_path to it below.
    $runtimeRoot = [string]$env:AGENT_BRIDGE_RUNTIME_ROOT
    if (-not (Test-AbsoluteDirectory $runtimeRoot)) { Stop-Unknown 'runtime_root_missing' $alertKey }
    $expectedEventsPath = [IO.Path]::GetFullPath((Join-Path (Join-Path $runtimeRoot 'shared') 'events.jsonl'))

    # --- per-thread ledger under its own exclusive lock (the relay lock is not assumed) ---------
    $auditDir = Join-Path $Worktree '.codex-audit'
    $journal = Join-Path $auditDir 'wd-turn-loop'
    Assert-NoReparsePoint $auditDir
    Assert-NoReparsePoint $journal
    [void][IO.Directory]::CreateDirectory($journal)
    Assert-NoReparsePoint $auditDir
    Assert-NoReparsePoint $journal
    $ledgerPath = Join-Path $journal ('continuity-alert-v1-' + $ThreadId + '.json')
    $overflowPath = Join-Path $journal ("continuity-alert-overflow-v1-" + $ThreadId + ".json")
    $lockPath = Join-Path $journal ('continuity-alert-v1-' + $ThreadId + '.lock')
    Assert-NoReparsePoint $ledgerPath
    Assert-NoReparsePoint $lockPath

    $lock = $null
    try {
        try {
            $lock = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite,
                [IO.FileShare]::None)
        } catch { Stop-Unknown 'ledger_locked' $alertKey }

        $ledger = [ordered]@{schema = $LedgerSchema; agent = $Agent; thread_id = $ThreadId; entries = @()}
        if ([IO.File]::Exists($ledgerPath)) {
            if ((New-Object IO.FileInfo($ledgerPath)).Length -gt $MaxLedgerBytes) { Stop-Unknown 'ledger_oversized' $alertKey }
            $parsed = $null
            try { $parsed = [IO.File]::ReadAllText($ledgerPath, [Text.Encoding]::UTF8) | ConvertFrom-Json }
            catch { Stop-Unknown 'ledger_corrupt' $alertKey }
            if ($null -eq $parsed -or -not $parsed.PSObject.Properties['schema'] -or
                -not $parsed.PSObject.Properties['entries'] -or -not $parsed.PSObject.Properties['agent'] -or
                -not $parsed.PSObject.Properties['thread_id'] -or $parsed.schema -cne $LedgerSchema) {
                Stop-Unknown 'ledger_corrupt' $alertKey
            }
            if ($parsed.agent -cne $Agent -or $parsed.thread_id -cne $ThreadId) {
                Stop-Unknown 'ledger_identity_mismatch' $alertKey
            }
            $entries = @()
            foreach ($entry in @($parsed.entries)) {
                if ($null -eq $entry -or -not $entry.PSObject.Properties['key'] -or
                    -not $entry.PSObject.Properties['status'] -or
                    [string]$entry.key -cnotmatch '^[0-9a-f]{64}$' -or
                    [string]$entry.status -cnotin @('submitting', 'published', 'queued', 'uncertain')) {
                    Stop-Unknown 'ledger_corrupt' $alertKey
                }
                $entries += $entry
            }
            $ledger.entries = $entries
        }

        $hold = Get-HoldFingerprint
        $incident = if ($hold) { $hold } else { $alertKey }
        $lastIndex = $ledger.entries.Count - 1
        if ($lastIndex -ge 0 -and $ledger.entries[$lastIndex].PSObject.Properties['reason'] -and
            $ledger.entries[$lastIndex].reason -ceq $LedgerFullReason) { $lastIndex-- }
        $reopen = $false
        for ($index = $lastIndex; $index -ge 0; $index--) {
            $entry = $ledger.entries[$index]
            $sameKey = ([string]$entry.key -ceq $alertKey)
            $sameIncident = ($entry.PSObject.Properties['incident'] -and $entry.incident -ceq $incident)
            # Upgrade compatibility, last entry only. The stored incident must be
            # exactly the unblanked value of the bytes verified now, with the same
            # key, task and reason, and the saved digest (where present) must be
            # this digest. That proves a byte-identical checkpoint, so the stored
            # status is answered. No legacy normalization is applied and nothing
            # is rewritten: changed evidence and A -> B -> A still reopen below.
            if ($hold -and $sameKey -and !$sameIncident -and $index -eq $lastIndex -and $script:HoldUnblanked -and
                $entry.PSObject.Properties['incident'] -and $entry.incident -ceq $script:HoldUnblanked -and
                $entry.PSObject.Properties['task_id'] -and $entry.task_id -ceq $TaskId -and
                $entry.PSObject.Properties['reason'] -and $entry.reason -ceq $Reason -and
                (!$entry.PSObject.Properties['checkpoint_digest'] -or
                    $entry.checkpoint_digest -ceq $CheckpointDigest)) {
                $sameIncident = $true
            }
            # Receipt of a sender that stored no incident, whose launcher still
            # hashed the wake time into the progress key: after the upgrade the
            # key no longer matches. Last entry only. The stored digest must be
            # the digest of the bytes verified now, which proves a byte-identical
            # checkpoint. The stored key must be the progress-key form of the
            # stored progress key, which excludes a reopening or a channel
            # notice. Task and reason must match. The stored status is then
            # answered below; nothing is sent and the receipt is not rewritten.
            # Any changed byte misses this branch and is published as before.
            if ($hold -and !$sameKey -and !$sameIncident -and $index -eq $lastIndex -and
                !$entry.PSObject.Properties['incident'] -and
                $entry.PSObject.Properties['task_id'] -and $entry.task_id -ceq $TaskId -and
                $entry.PSObject.Properties['reason'] -and $entry.reason -ceq $Reason -and
                $entry.PSObject.Properties['checkpoint_digest'] -and
                $entry.checkpoint_digest -is [string] -and
                $entry.checkpoint_digest -ceq $CheckpointDigest -and
                $entry.PSObject.Properties['progress_key'] -and
                $entry.progress_key -is [string] -and
                $entry.progress_key -cmatch '^[0-9a-f]{64}$' -and
                [string]$entry.key -ceq (Get-Sha256Hex ($Agent + "`n" + $ThreadId + "`n" + $Reason +
                        "`nprogress`n" + $entry.progress_key))) {
                $sameIncident = $true
            }
            if (!$sameKey -and !$sameIncident) { continue }

            # Legacy key-only receipts lack lifecycle information. Never
            # guess that a queued or uncertain submission is safe to retry.
            $known = $entry.PSObject.Properties['task_id'] -and $entry.PSObject.Properties['reason']
            $changed = $known -and !$unavailable -and (
                $index -ne $lastIndex -or $entry.task_id -cne $TaskId -or
                $entry.reason -cne $Reason -or ($entry.PSObject.Properties['incident'] -and !$sameIncident))
            if ($changed -and ($entry.status -ceq 'published' -or
                ($hold -and $entry.PSObject.Properties['incident'] -and !$sameIncident))) {
                # A -> B -> A needs its own durable key, including on retry.
                $reopen = $true
                continue
            }
            $alertKey = $entry.key
            if ($entry.status -ceq 'published') {
                Write-AlertResult -Status 'already_reported' -AlertKey $alertKey -Extra @{delivery_status = 'canonical'}
            }
            if ($entry.status -ceq 'queued') {
                Write-AlertResult -Status 'queued' -AlertKey $alertKey -Extra @{delivery_status = 'queued'}
            }
            Stop-Unknown 'delivery_uncertain' $alertKey
        }
        if ($reopen) {
            $alertKey = Get-Sha256Hex ("reopen|" + $incident + "|" + $ledger.entries[$lastIndex].key)
        }
        if ($ledger.entries.Count -ge $MaxLedgerEntries) { Stop-Capacity 'ledger_full' }

        # The last slot is reserved for one notice that the channel is closing; the requested
        # alert is not sent. The notice key is per thread, so it can only ever be spent once.
        $capacityNotice = (@($ledger.entries).Count -eq ($MaxLedgerEntries - 1))
        $sendKey = $alertKey
        $sendReason = $Reason
        if ($capacityNotice) {
            $sendKey = Get-Sha256Hex ($Agent + "`n" + $ThreadId + "`n" + $LedgerFullReason)
            $sendReason = $LedgerFullReason
        }

        # --- trust: anchored manifest, then every pinned bridge helper the writer may load ---
        $manifestPath = Join-Path $bundle 'deployment-manifest.json'
        if (-not [IO.File]::Exists($manifestPath)) { Stop-Unknown 'manifest_missing' $alertKey }
        if ((Get-FileSha256Upper $manifestPath) -cne $expectedHash.ToUpperInvariant()) {
            Stop-Unknown 'manifest_hash_mismatch' $alertKey
        }
        $manifest = $null
        try { $manifest = [IO.File]::ReadAllText($manifestPath, [Text.Encoding]::UTF8) | ConvertFrom-Json }
        catch { Stop-Unknown 'manifest_corrupt' $alertKey }
        if ($null -eq $manifest -or -not $manifest.PSObject.Properties['files']) { Stop-Unknown 'manifest_corrupt' $alertKey }
        $writerRelative = $BinPrefix + 'Write-AgentEvent.ps1'
        $pinned = @($manifest.files.PSObject.Properties | Where-Object {
            $_.Name.StartsWith($BinPrefix, [StringComparison]::Ordinal) -and
            $_.Name.EndsWith('.ps1', [StringComparison]::Ordinal)
        })
        if (-not @($pinned | Where-Object { $_.Name -ceq $writerRelative })) { Stop-Unknown 'writer_not_pinned' $alertKey }
        foreach ($entry in $pinned) {
            $file = Join-Path $bundle ($entry.Name.Replace('/', [IO.Path]::DirectorySeparatorChar))
            if (-not [IO.File]::Exists($file) -or
                (Get-FileSha256Upper $file) -cne ([string]$entry.Value).ToUpperInvariant()) {
                Stop-Unknown 'helper_hash_mismatch' $alertKey
            }
        }
        $writer = Join-Path $bundle ($writerRelative.Replace('/', [IO.Path]::DirectorySeparatorChar))

        # --- durable intent, then publish ---------------------------------------------------------
        $intent = [ordered]@{key = $sendKey; status = 'submitting'; reason = $sendReason; task_id = $TaskId;
            checkpoint_digest = $CheckpointDigest; progress_key = $ProgressKey;
            at_utc = [DateTimeOffset]::UtcNow.ToString('o');
            delivery_status = ''; event_ts_utc = ''}
        if (!$capacityNotice -and ($hold -or $sendKey -cne $incident)) { $intent.incident = $incident }
        # The final write after the call must not be able to fail on size: check the entry at
        # its largest possible shape now, before anything is sent.
        $largest = [ordered]@{}
        foreach ($name in @($intent.Keys)) { $largest[$name] = $intent[$name] }
        $largest.status = 'submitting'
        $largest.delivery_status = 'suppressed'
        $largest.event_ts_utc = 'x' * $MaxEventTsLength
        $probe = [ordered]@{schema = $ledger.schema; agent = $ledger.agent; thread_id = $ledger.thread_id;
            entries = @(@($ledger.entries) + @($largest))}
        if ([Text.Encoding]::UTF8.GetByteCount((ConvertTo-Json -InputObject $probe -Depth 6 -Compress)) -gt $MaxLedgerBytes) {
            Stop-Capacity 'ledger_oversized'
        }
        $ledger.entries = @($ledger.entries) + @($intent)
        Write-LedgerAtomic $ledgerPath $ledger
        if ($capacityNotice) {
            # Count the displaced request, never the notice's transport result,
            # and only after the notice's entry is durable: a crash in between
            # leaves this refusal uncounted, and the retry is counted as its own
            # ledger_full refusal. Counting first could count one refusal twice.
            $accounting = 'recorded'
            try { Register-CapacityDrop $overflowPath }
            catch { $accounting = 'unknown' }
        }

        $message = 'Continuity alert: lane ' + $Agent + ' needs operator reconciliation (' + $sendReason +
            '). Task ' + $TaskId + '. This notice grants no authority and requests no lane action.'
        if ($capacityNotice) {
            $message = 'Continuity alert: lane ' + $Agent + ' alert ledger is full (' + $sendReason +
                '). Further continuity alerts for this thread are NOT sent until the ledger is ' +
                'reconciled through the reviewed maintenance procedure. Task ' + $TaskId +
                '. This notice grants no authority and requests no lane action.'
        }
        $payload = ConvertTo-Json -Compress -InputObject ([ordered]@{schema = 'wd.continuity-alert.v1';
            agent = $Agent; task_id = $TaskId; reason = $sendReason; checkpoint_digest = $CheckpointDigest;
            alert_key = $sendKey; authority = 'none'})
        $outcome = 'uncertain'
        $deliveryStatus = ''
        $eventTs = ''
        try {
            $raw = (& $writer -Agent $Agent -Type message -Status continuity_alert -TaskId $TaskId -To operator `
                -Message $message -PayloadJson $payload -ReceiptJson | Out-String).Trim()
            $receipt = $raw | ConvertFrom-Json
            $delivery = $receipt._bridge_delivery
            # Bind the receipt to THIS event; never infer completion from a clean return.
            if ($receipt.agent -ceq $Agent -and $receipt.type -ceq 'message' -and
                $receipt.status -ceq 'continuity_alert' -and $receipt.to -ceq 'operator' -and
                $receipt.task_id -ceq $TaskId -and $delivery.accepted -eq $true -and
                $delivery.PSObject.Properties['events_path'] -and
                [string]$delivery.events_path -and [IO.Path]::IsPathRooted([string]$delivery.events_path) -and
                [IO.Path]::GetFullPath([string]$delivery.events_path).Equals($expectedEventsPath,
                    [StringComparison]::OrdinalIgnoreCase)) {
                if ($delivery.delivery_status -ceq 'canonical' -and $delivery.canonical_durable -eq $true) {
                    $outcome = 'published'
                } elseif ($delivery.delivery_status -ceq 'queued') {
                    $outcome = 'queued'
                }
                # Record only known values: receipt text is untrusted and the size was pre-checked.
                if ([string]$delivery.delivery_status -cin @('canonical', 'queued', 'suppressed')) {
                    $deliveryStatus = [string]$delivery.delivery_status
                }
                if ($receipt.PSObject.Properties['ts_utc']) {
                    # pwsh 7 ConvertFrom-Json turns the timestamp into a DateTime whose
                    # [string] form is culture-specific; report ISO 8601 UTC in both shells.
                    $tsValue = $receipt.ts_utc
                    if ($tsValue -is [DateTime]) { $eventTs = $tsValue.ToUniversalTime().ToString('o') }
                    else { $eventTs = [string]$tsValue }
                    # Untrusted receipt text: never let it grow the entry past the pre-checked size.
                    if ($eventTs.Length -gt $MaxEventTsLength) { $eventTs = '' }
                }
            }
        } catch {
            $outcome = 'uncertain'
        }
        $intent.status = $outcome
        $intent.delivery_status = $deliveryStatus
        $intent.event_ts_utc = $eventTs
        Write-LedgerAtomic $ledgerPath $ledger
        if ($capacityNotice) {
            # The requested alert was not sent: report the closing channel, never success.
            Write-AlertResult -Status 'unknown' -AlertKey $alertKey -Extra @{reason_code = 'ledger_full';
                overflow_accounting = $accounting; ledger_full_notice = $outcome; notice_key = $sendKey}
        }
        if ($outcome -ceq 'uncertain') { Stop-Unknown 'delivery_uncertain' $alertKey }
        Write-AlertResult -Status $outcome -AlertKey $alertKey -Extra @{delivery_status = $deliveryStatus; event_ts_utc = $eventTs}
    } finally {
        if ($null -ne $lock) { $lock.Dispose() }
    }
}

try {
    Invoke-ContinuityAlert
} catch {
    if ($null -eq $script:AlertResult -or $_.Exception.Message -cne $ResultMarker) {
        # Any unforeseen failure is visible as unknown, never as success.
        $script:AlertResult = [ordered]@{schema = 'wd.continuity-alert-result.v1'; status = 'unknown';
            alert_key = ''; reason_code = 'internal_error'}
    }
}
if ($script:AlertResult.status -ceq 'unknown') { $global:LASTEXITCODE = 1 } else { $global:LASTEXITCODE = 0 }
Write-Output (ConvertTo-Json -InputObject $script:AlertResult -Compress -Depth 4)
