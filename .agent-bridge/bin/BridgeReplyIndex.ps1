#requires -Version 5.1
# Derived parse cache only. The canonical prefix is rehashed on every query.
# Deleting this file's cache is safe; no cursor or authoritative event is changed.
. (Join-Path $PSScriptRoot 'BridgeIncrementalReader.ps1')
. (Join-Path $PSScriptRoot 'BridgeRequestContract.ps1')
. (Join-Path $PSScriptRoot 'BridgeVerifiedChain.ps1')

function Test-BridgeReplyChainPin {
    param([AllowNull()] [AllowEmptyString()] [string]$Pin = '')
    return [bool](Test-BridgeChainHistoryPin -Pin $Pin)
}

function Get-BridgeReplySnapshotMaxBytes {
    # Bound the canonical prefix separately from each page and the derived JSON cache.
    return [int64]1GB
}

function Get-BridgeReplyCacheMaxBytes {
    # Bound both reader admission and writer publication by the serialized
    # UTF-8 envelope, including JSON escaping.
    return [int64]128MB
}

function Get-BridgeReplyTextHash {
    param([string]$Text)
    $sha=[Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Text))).Replace('-','') }
    finally { $sha.Dispose() }
}

function Get-BridgeReplyPrefixHash {
    param([string]$Path,[int64]$Length)
    $stream=[IO.File]::Open($Path,[IO.FileMode]::Open,[IO.FileAccess]::Read,([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
    try { return Get-BridgeReplyStreamPrefixHash -Stream $stream -Length $Length }
    finally { $stream.Dispose() }
}

function Get-BridgeReplyStreamPrefixHash {
    param([IO.Stream]$Stream,[int64]$Length)
    if ($Length -lt 0 -or $Length -gt (Get-BridgeReplySnapshotMaxBytes)) { throw 'Reply index prefix exceeds bounds' }
    $sha=[Security.Cryptography.SHA256]::Create()
    try {
        [void]$Stream.Seek(0,[IO.SeekOrigin]::Begin)
        $buffer=New-Object byte[] 1048576
        $remaining=$Length
        while ($remaining -gt 0) {
            $read=$stream.Read($buffer,0,[int][Math]::Min($remaining,$buffer.Length))
            if ($read -eq 0) { throw 'Canonical prefix truncated during index verification' }
            [void]$sha.TransformBlock($buffer,0,$read,$null,0)
            $remaining-=$read
        }
        [void]$sha.TransformFinalBlock($buffer,0,0)
        return [BitConverter]::ToString($sha.Hash).Replace('-','')
    } finally { $sha.Dispose() }
}

function Assert-BridgeReplySnapshotStable {
    param([string]$Path,$Cursor,[string]$PrefixHash,[switch]$RequireGeneration,
        [AllowNull()] [AllowEmptyString()] [string]$WakeGenerationPath)
    $state=Get-BridgeCursorValidation -Cursor $Cursor
    if ($null -eq $Cursor -or -not $state.valid) { throw 'Invalid reply snapshot cursor' }
    $useWakeGeneration=$PSBoundParameters.ContainsKey('WakeGenerationPath')
    $generationPath=if ($useWakeGeneration) {
        Resolve-BridgeWakeGenerationPath -Path $Path -WakeGenerationPath $WakeGenerationPath
    } else { Get-BridgeEventGenerationPath -Path $Path }
    if ($RequireGeneration -and -not $generationPath) { throw 'Reply snapshot requires a generation record' }
    if ($generationPath) {
        $generation=Read-BridgeGenerationToken -Path $generationPath
        if ($generation.status -cne 'OK' -or $generation.generation -cne $state.generation) {
            throw 'Canonical generation changed after reply snapshot'
        }
    } elseif ($null -ne $state.generation) { throw 'Canonical generation sidecar disappeared' }
    $stream=Open-BridgeLogReadStream -Path $Path
    try {
        if ((Get-BridgeLogFileIdentity -Stream $stream) -cne $state.file_identity -or $stream.Length -lt $state.offset) {
            throw 'Canonical identity changed or prefix truncated after reply snapshot'
        }
        # Verify only the frozen prefix on this same handle. Appends, including
        # an unfinished next row, belong to the next query and are not parsed.
        if ((Get-BridgeReplyStreamPrefixHash -Stream $stream -Length $state.offset) -cne $PrefixHash) {
            throw 'Canonical prefix changed after reply snapshot'
        }
        $current=Open-BridgeLogReadStream -Path $Path
        try {
            if ((Get-BridgeLogFileIdentity -Stream $current) -cne $state.file_identity -or $current.Length -lt $state.offset) {
                throw 'Canonical identity changed during reply snapshot verification'
            }
        } finally { $current.Dispose() }
        if (-not $useWakeGeneration -and (Get-BridgeEventGenerationPath -Path $Path) -cne $generationPath) {
            throw 'Canonical generation configuration changed'
        }
        if ($generationPath) {
            $after=Read-BridgeGenerationToken -Path $generationPath
            if ($after.status -cne 'OK' -or $after.generation -cne $state.generation) { throw 'Canonical generation changed during reply snapshot verification' }
        }
    } finally { $stream.Dispose() }
}

function ConvertFrom-BridgeReplyCacheJson {
    param([string]$Text)
    $arguments=@{ErrorAction='Stop'}
    if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) { $arguments.DateKind='String' }
    $Text | ConvertFrom-Json @arguments
}

function Read-BridgeReplyIndexPages {
    # Reads one snapshot as bounded canonical pages up to the EOF observed by the
    # first page, so the per-call row bound of the reader does not cap the index.
    # Every page keeps the reader's identity, generation and JSON checks; any
    # refusal, truncation below the frozen EOF or missing progress fails the
    # whole snapshot. Only request and reply rows are retained.
    param([string]$Path,$Cursor=$null,[int64]$MaxBytes=(Get-BridgeReplySnapshotMaxBytes),
        [switch]$SealedReplyHistory,
        [ValidateRange(1,67108864)][int]$PageBytes=67108864,[ValidateRange(1,100000)][int]$PageRows=100000,
        [switch]$RequireGeneration,[AllowNull()] [AllowEmptyString()] [string]$WakeGenerationPath)
    $readOptions=@{}
    if ($RequireGeneration) { $readOptions.RequireGeneration=$true }
    if ($PSBoundParameters.ContainsKey('WakeGenerationPath')) { $readOptions.WakeGenerationPath=$WakeGenerationPath }
    $rows=[Collections.Generic.List[object]]::new()
    if ($SealedReplyHistory) { $readOptions.SealedReplyHistory=$true }
    $parsedRows=0
    $pages=0
    $snapshotLength=-1L
    while ($true) {
        $offset=if ($null -eq $Cursor) { 0L } else { [int64]$Cursor.offset }
        $limit=if ($snapshotLength -lt 0) { [int64]$PageBytes } else { [Math]::Min([int64]$PageBytes,$snapshotLength-$offset) }
        $page=Read-BridgeEventDelta -Path $Path -Cursor $Cursor -MaxBytes $limit -MaxRows $PageRows @readOptions
        $pages++
        if ($page.status -cin @('BLOCKED','RETRY')) {
            if ($page.reason -ceq 'record_exceeds_max_bytes' -and $limit -lt $PageBytes) {
                # The frozen EOF, not the page size, cut an unfinished final append.
                return New-BridgeLogReadResult -Status 'IDLE' -Reason 'partial_record' -RequestedOffset $offset -CandidateCursor $Cursor -SnapshotLength $snapshotLength
            }
            return $page
        }
        if ($snapshotLength -lt 0) {
            $snapshotLength=[int64]$page.snapshot_length
            if ($snapshotLength -gt $MaxBytes) {
                return New-BridgeLogReadResult -Status 'BLOCKED' -Reason 'snapshot_exceeds_bounds' -RequestedOffset $offset -SnapshotLength $snapshotLength
            }
        } elseif ([int64]$page.snapshot_length -lt $snapshotLength) {
            return New-BridgeLogReadResult -Status 'RETRY' -Reason 'log_truncated' -RequestedOffset $offset -SnapshotLength $page.snapshot_length
        }
        if ($null -eq $page.candidate_cursor) {
            if ($pages -eq 1) { return $page }
            return New-BridgeLogReadResult -Status 'BLOCKED' -Reason 'snapshot_incomplete' -RequestedOffset $offset -SnapshotLength $snapshotLength
        }
        # Chain manifests count LF records, even for the historical two-event row.
        if ($SealedReplyHistory -and $page.status -ceq 'OK') { $parsedRows+=$page.physical_rows }
        else { $parsedRows+=@($page.rows).Count }
        foreach ($row in @($page.rows)) {
            if ((Get-BridgeContractField $row 'request_id') -or (Get-BridgeContractField $row 'in_reply_to_request_id')) {
                $rows.Add($row)
            }
        }
        $next=[int64]$page.candidate_cursor.offset
        $Cursor=$page.candidate_cursor
        if ($next -ge $snapshotLength) { break }
        if ($next -le $offset) {
            # All remaining bytes read without a complete row is an unfinished
            # final append: stop before it and let the caller report incomplete.
            $validationBytes=if ($offset -gt 0) { 1L } else { 0L }
            if ($page.bytes_read - $validationBytes -ge $snapshotLength - $offset) { break }
            return New-BridgeLogReadResult -Status 'BLOCKED' -Reason 'snapshot_no_progress' -RequestedOffset $offset -SnapshotLength $snapshotLength
        }
    }
    [pscustomobject]@{status=$page.status;reason=$page.reason;rows=$rows.ToArray();parsed_rows=$parsedRows;pages=$pages;
        candidate_cursor=$Cursor;snapshot_length=$snapshotLength}
}

function Get-BridgeReplyHistory {
    # One cold cut (wd-history-v1) or rolling sealed chain (wd-history-chain-v1),
    # same rule as tools/check_bridge_changes_requested.py: the launcher pins the
    # complete approved byte sequence independently of mutable files beside the log.
    # Returns $null for an ordinary single-file log. Trust is never inferred from
    # the archive directory, events.chain.json or events.generation.json alone.
    param([string]$Path)
    $full=[IO.Path]::GetFullPath($Path)
    $archiveRoot=Join-Path (Split-Path -Parent $full) 'archive'
    $generation=''
    $generationPath=Get-BridgeEventGenerationPath -Path $full
    if ($generationPath) {
        $token=Read-BridgeGenerationToken -Path $generationPath
        if ($token.status -ceq 'OK') { $generation=[string]$token.generation }
    }
    $pin=[Environment]::GetEnvironmentVariable('WD_BRIDGE_EXPECTED_HISTORY')
    if ($null -ne $pin -and $pin.StartsWith('wd-history-chain-',[StringComparison]::Ordinal)) {
        if ((Split-Path -Leaf $full) -cne 'events.jsonl') {
            throw 'Reply history chain pin requires events.jsonl; pending/answered cannot be inferred'
        }
        if ($generationPath) {
            throw 'Reply history chain pin forbids events.generation.json; pending/answered cannot be inferred'
        }
        $parsedPin=ConvertFrom-BridgeChainHistoryPin -Pin $pin
        return [pscustomobject]@{mode='chain';pin=$pin;generation=$parsedPin.Pin;chain_pin=$parsedPin;active=$full}
    }
    if ($null -eq $pin -and -not $generation.StartsWith('wd-history-',[StringComparison]::Ordinal)) {
        # A sealed part, chain manifest or seal-intent without its pin would silently shorten history.
        Assert-BridgeNoOrphanChainArtifacts -EventsPath $full -ForUnsplit
        return $null
    }
    Assert-BridgeNoOrphanChainArtifacts -EventsPath $full
    $match=[regex]::Match($generation,'\Awd-history-v1-([1-9][0-9]{0,17})-([1-9][0-9]{0,17})-([0-9a-f]{64})\z')
    if (-not $match.Success -or $pin -cne $generation -or (Split-Path -Leaf $full) -cne 'events.jsonl') {
        throw 'Reply history pin is missing or inconsistent; pending/answered cannot be inferred'
    }
    $cut=[int64]$match.Groups[1].Value
    $size=[int64]$match.Groups[2].Value
    if ($cut -ge $size -or $size -gt (Get-BridgeReplySnapshotMaxBytes)) {
        throw 'Reply history bounds differ; pending/answered cannot be inferred'
    }
    [pscustomobject]@{mode='v1';generation=$generation;cut=$cut;size=$size;digest=$match.Groups[3].Value;active=$full
        archive=(Join-Path $archiveRoot ($match.Groups[3].Value+'.jsonl'))}
}

function Open-BridgeReplyHistoryArchive {
    # The sealed part is immutable: deny writers, rename and delete while it is read.
    param($History)
    $info=New-Object IO.FileInfo($History.archive)
    if (-not $info.Exists -or ($info.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $info.Length -ne $History.cut) {
        throw 'Reply history archive is missing or differs; pending/answered cannot be inferred'
    }
    $stream=[IO.File]::Open($History.archive,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
    if ($stream.Length -ne $History.cut) { $stream.Dispose(); throw 'Reply history archive is missing or differs; pending/answered cannot be inferred' }
    return ,$stream
}

function Assert-BridgeReplyHistoryDigest {
    # Sealed bytes followed by the retained bytes of the active file must be
    # exactly the pinned original; both parts must end on a complete row.
    param($History,[IO.Stream]$Archive)
    $sha=[Security.Cryptography.SHA256]::Create()
    $active=$null
    try {
        $buffer=New-Object byte[] 1048576
        $active=Open-BridgeLogReadStream -Path $History.active
        $retained=$History.size-$History.cut
        if ($active.Length -lt $retained) { throw 'Reply history retained part is incomplete; pending/answered cannot be inferred' }
        foreach ($part in @(@{stream=$Archive;length=$History.cut},@{stream=$active;length=$retained})) {
            [void]$part.stream.Seek(0,[IO.SeekOrigin]::Begin)
            $remaining=[int64]$part.length
            $last=-1
            while ($remaining -gt 0) {
                $read=$part.stream.Read($buffer,0,[int][Math]::Min($remaining,$buffer.Length))
                if ($read -eq 0) { throw 'Reply history part truncated; pending/answered cannot be inferred' }
                [void]$sha.TransformBlock($buffer,0,$read,$null,0)
                $last=$buffer[$read-1]
                $remaining-=$read
            }
            if ($last -ne 10) { throw 'Reply history part ends inside a row; pending/answered cannot be inferred' }
        }
        [void]$sha.TransformFinalBlock($buffer,0,0)
        if ([BitConverter]::ToString($sha.Hash).Replace('-','').ToLowerInvariant() -cne $History.digest) {
            throw 'Reply history digest differs; pending/answered cannot be inferred'
        }
    } finally {
        if ($null -ne $active) { $active.Dispose() }
        $sha.Dispose()
    }
}

function Read-BridgeReplyIndex {
    param([string]$Path,[string]$CachePath,[switch]$NoCache,[switch]$RequireGeneration,
        [AllowNull()] [AllowEmptyString()] [string]$WakeGenerationPath)
    # Validate the canonical source before creating any derived cache artifact.
    # In particular an unset runtime root must not pollute a pinned code bundle
    # with shared/cache lock files before reporting its missing canonical log.
    $sourceProbe=Open-BridgeLogReadStream -Path $Path
    $sourceProbe.Dispose()
    # $null for an ordinary log. After a cold cut the index is the verified
    # sealed part followed by the active rows; any doubt throws.
    $history=Get-BridgeReplyHistory -Path $Path
    $archive=$null
    $chainSession=$null
    $lock=$null
    $cache=$null
    $cacheStatus='disabled'
    $cacheMaxBytes=Get-BridgeReplyCacheMaxBytes
    $readOptions=@{}
    if ($RequireGeneration) { $readOptions.RequireGeneration=$true }
    $parserStamp='date-strings-v1:'+ $PSVersionTable.PSVersion.ToString()
    if ($PSBoundParameters.ContainsKey('WakeGenerationPath')) {
        $readOptions.WakeGenerationPath=Resolve-BridgeWakeGenerationPath -Path $Path -WakeGenerationPath $WakeGenerationPath
        # A cache derived under one generation source cannot be reused under another.
        $parserStamp += ':wake-generation:' + $readOptions.WakeGenerationPath
    }
    if ($null -ne $history) {
        # A cache holds the sealed rows only when it was derived under this exact
        # history; one derived before the cut or without the archive is never reused.
        # Old readers reject the exact historical pair on a cold read.
        # A rollback must not let them consume a cache built by this parser.
        $parserStamp += ':sealed-pair-v1:history:' + $history.generation
    }
    if (-not $NoCache) {
        # A different JSON parser must neither overwrite nor lock our cache.
        # Keep the stamp check inside the envelope as a second independent guard.
        $parserKey=(Get-BridgeReplyTextHash $parserStamp).Substring(0,24).ToLowerInvariant()
        $CachePath=Join-Path (Split-Path -Parent $CachePath) ([IO.Path]::GetFileNameWithoutExtension($CachePath)+'.'+$parserKey+'.json')
    }
    try {
        if ($null -ne $history) {
            # Verified on every query, cached or not, before any derived artifact.
            if ($history.mode -ceq 'chain') {
                $chainSession=Open-BridgeVerifiedChainSession -EventsPath $Path -Pin $history.pin
            } else {
                $archive=Open-BridgeReplyHistoryArchive $history
                Assert-BridgeReplyHistoryDigest $history $archive
            }
        }
        if (-not $NoCache) {
            try {
                # Keep cache files in an ordinary directory, never follow aliases.
                . (Join-Path $PSScriptRoot 'BridgeResourceScope.ps1')
                [void](Resolve-BridgeUnaliasedPath $CachePath)
                [void][IO.Directory]::CreateDirectory((Split-Path -Parent $CachePath))
                $lock=[IO.File]::Open(($CachePath+'.lock'),[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
                $cacheStatus='rebuilt'
                if (Test-Path -LiteralPath $CachePath -PathType Leaf) {
                    if ((Get-Item -LiteralPath $CachePath).Length -gt $cacheMaxBytes) { throw 'oversized derived index' }
                    $envelope=ConvertFrom-BridgeReplyCacheJson ([IO.File]::ReadAllText($CachePath))
                    if ($envelope.schema -cne 'wd.reply-index-envelope.v1' -or
                        (Get-BridgeReplyTextHash $envelope.content) -cne $envelope.sha256) { throw 'damaged derived index' }
                    $candidate=ConvertFrom-BridgeReplyCacheJson $envelope.content
                    if ($candidate.schema -cne 'wd.reply-index.v1' -or $candidate.parser_stamp -cne $parserStamp -or $candidate.complete -ne $true -or
                        $candidate.path -cne [IO.Path]::GetFullPath($Path) -or
                        $candidate.row_count -ne @($candidate.rows).Count -or
                        $candidate.cursor.offset -ne $candidate.snapshot_length -or
                        ($null -ne $chainSession -and (
                            [int64]$candidate.snapshot_length -lt $chainSession.Pin.ActivePrefixLength -or
                            [string]$candidate.cursor.file_identity -cne $chainSession.Pin.FileIdentity)) -or
                        (Get-BridgeReplyPrefixHash $Path $candidate.snapshot_length) -cne $candidate.prefix_sha256) {
                        throw 'derived index does not cover the canonical prefix'
                    }
                    $cache=$candidate
                    $cacheStatus='incremental'
                }
            } catch {
                # Cache availability/integrity is never evidence of no answer.
                $cache=$null
                $cacheStatus='rebuilt'
                if ($null -eq $lock) { $cacheStatus='uncached' }
            }
        }
        $rows=[Collections.Generic.List[object]]::new()
        $parsedRows=0
        if ($null -ne $cache) {
            foreach ($row in @($cache.rows)) { $rows.Add($row) }
            # As in the cold path, hash what exists before paging, so a byte rewritten
            # in the delta after its page was parsed is never cached as complete.
            $length=(Get-Item -LiteralPath $Path).Length
            $beforeHash=Get-BridgeReplyPrefixHash $Path $length
            $snapshot=Read-BridgeReplyIndexPages -Path $Path -Cursor $cache.cursor @readOptions
            # Rotation/truncation/generation changes invalidate the derived index.
            if ($snapshot.status -cin @('BLOCKED','RETRY')) { $cache=$null; $rows.Clear(); $cacheStatus='rebuilt' }
            elseif ((Get-BridgeReplyPrefixHash $Path $length) -cne $beforeHash) { throw 'Canonical prefix changed while reading the reply delta' }
        }
        if ($null -eq $cache) {
            $length=(Get-Item -LiteralPath $Path).Length
            $beforeHash=Get-BridgeReplyPrefixHash $Path $length
            $snapshot=Read-BridgeReplyIndexPages -Path $Path @readOptions
            if ((Get-BridgeReplyPrefixHash $Path $length) -cne $beforeHash) { throw 'Canonical prefix changed while rebuilding reply index' }
        }
        if ($snapshot.status -cin @('BLOCKED','RETRY') -or $null -eq $snapshot.candidate_cursor -or
            $snapshot.candidate_cursor.offset -ne $snapshot.snapshot_length) {
            throw ('Reply snapshot is incomplete; pending/answered cannot be inferred: '+$snapshot.reason)
        }
        if ($null -ne $chainSession -and (
            [int64]$snapshot.snapshot_length -lt $chainSession.Pin.ActivePrefixLength -or
            [string]$snapshot.candidate_cursor.file_identity -cne $chainSession.Pin.FileIdentity -or
            (-not $PSBoundParameters.ContainsKey('WakeGenerationPath') -and $null -ne $snapshot.candidate_cursor.generation))) {
            throw 'Reply chain active snapshot differs from launch pin; pending/answered cannot be inferred'
        }
        $sealedParsed=0
        if ($null -eq $cache -and $null -ne $history) {
            # Cold or rebuilt: sealed rows first, in original order. The handles
            # above deny writers, so these are the bytes just verified.
            if ($history.mode -ceq 'chain') {
                for ($segIndex=0; $segIndex -lt $chainSession.Segments.Length; $segIndex++) {
                    $seg=$chainSession.Segments[$segIndex]
                    $sealed=Read-BridgeReplyIndexPages -Path $seg.Path -SealedReplyHistory
                    if ($sealed.status -cin @('BLOCKED','RETRY') -or $null -eq $sealed.candidate_cursor -or
                        $null -ne $sealed.candidate_cursor.generation -or
                        [string]$sealed.candidate_cursor.file_identity -cne $seg.FileIdentity -or
                        [int64]$sealed.candidate_cursor.offset -ne $seg.Bytes -or
                        [int64]$sealed.snapshot_length -ne $seg.Bytes -or
                        [int64]$sealed.parsed_rows -ne $seg.Rows) {
                        throw ('Reply history chain segment is incomplete; pending/answered cannot be inferred: '+$sealed.reason)
                    }
                    foreach ($row in @($sealed.rows)) { $rows.Add($row) }
                    $sealedParsed+=[int]$sealed.parsed_rows
                }
            } else {
                $sealed=Read-BridgeReplyIndexPages -Path $history.archive -SealedReplyHistory
                if ($sealed.status -cin @('BLOCKED','RETRY') -or $null -eq $sealed.candidate_cursor -or
                    $sealed.candidate_cursor.offset -ne $history.cut -or $sealed.snapshot_length -ne $history.cut) {
                    throw ('Reply history archive is incomplete; pending/answered cannot be inferred: '+$sealed.reason)
                }
                foreach ($row in @($sealed.rows)) { $rows.Add($row) }
                $sealedParsed=[int]$sealed.parsed_rows
            }
        }
        foreach ($row in @($snapshot.rows)) { $rows.Add($row) }
        $parsedRows=$sealedParsed+[int]$snapshot.parsed_rows
        $verifiedOldHash=$null
        if ($null -ne $cache) {
            $verifiedOldHash=Get-BridgeReplyPrefixHash $Path $cache.snapshot_length
            if ($verifiedOldHash -cne $cache.prefix_sha256) { throw 'Canonical indexed prefix changed during delta read' }
        }
        $unchanged=$null -ne $cache -and $cache.snapshot_length -eq $snapshot.snapshot_length
        $prefixHash=if ($unchanged) { $verifiedOldHash } else { Get-BridgeReplyPrefixHash $Path $snapshot.snapshot_length }
        # Recheck identity/generation after hashing, without reading later appends.
        Assert-BridgeReplySnapshotStable -Path $Path -Cursor $snapshot.candidate_cursor -PrefixHash $prefixHash @readOptions
        # A cut, a restore or another pin during the read invalidates the result.
        $historyAfter=Get-BridgeReplyHistory -Path $Path
        if (($null -eq $history) -ne ($null -eq $historyAfter) -or
            ($null -ne $history -and ($historyAfter.mode -cne $history.mode -or $historyAfter.generation -cne $history.generation))) {
            throw 'Reply history changed during snapshot; pending/answered cannot be inferred'
        }
        # The retained or chain bytes may have changed between the first check and
        # the snapshot's baseline hash. Recheck before publishing or caching.
        if ($null -ne $history) {
            if ($history.mode -ceq 'chain') {
                [void](Assert-BridgeVerifiedChainSession -Session $chainSession `
                    -RequiredActiveLength ([int64]$snapshot.snapshot_length) -ExpectedActivePrefixSha256 $prefixHash)
            } else {
                Assert-BridgeReplyHistoryDigest $history $archive
            }
        }
        if ($null -ne $lock -and -not $unchanged) {
            $content=[ordered]@{schema='wd.reply-index.v1';parser_stamp=$parserStamp;path=[IO.Path]::GetFullPath($Path);complete=$true;
                cursor=$snapshot.candidate_cursor;snapshot_length=$snapshot.snapshot_length;prefix_sha256=$prefixHash;
                row_count=$rows.Count;rows=@($rows)} | ConvertTo-Json -Depth 64 -Compress
            $envelope=@{schema='wd.reply-index-envelope.v1';content=$content;sha256=(Get-BridgeReplyTextHash $content)} | ConvertTo-Json -Compress
            if ([Text.Encoding]::UTF8.GetByteCount($envelope) -gt $cacheMaxBytes) {
                $cacheStatus='not_cacheable_envelope_exceeds_bounds_snapshot_valid'
            } else {
                $temporary=$CachePath+'.'+[guid]::NewGuid().ToString('N')+'.tmp'
                try {
                    [IO.File]::WriteAllText($temporary,$envelope,(New-Object Text.UTF8Encoding($false)))
                    if (Test-Path -LiteralPath $CachePath) { [IO.File]::Replace($temporary,$CachePath,[NullString]::Value) }
                    else { [IO.File]::Move($temporary,$CachePath) }
                } catch {
                    $cacheStatus='write_failed_snapshot_valid'
                } finally { if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary } }
            }
        }
        [pscustomobject]@{rows=@($rows);candidate_cursor=$snapshot.candidate_cursor;snapshot_length=$snapshot.snapshot_length;
            cache_status=$cacheStatus;cache_path=$(if ($NoCache) {$null} else {$CachePath});parsed_rows=$parsedRows;prefix_sha256=$prefixHash}
    } finally {
        if ($null -ne $lock) { $lock.Dispose() }
        if ($null -ne $archive) { $archive.Dispose() }
        if ($null -ne $chainSession) { Close-BridgeVerifiedChainSession -Session $chainSession }
    }
}
