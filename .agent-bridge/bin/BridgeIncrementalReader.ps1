#requires -Version 5.1

Set-StrictMode -Version Latest

. (Join-Path $PSScriptRoot 'BridgeLogReader.ps1')

function Test-BridgeFullyQualifiedFileSystemPath {
    param([AllowNull()] [AllowEmptyString()] [string] $Path)

    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    if ([System.IO.Path]::DirectorySeparatorChar -ne [char]92) {
        return (
            $Path.Length -gt 1 -and
            $Path.StartsWith(
                '/',
                [System.StringComparison]::Ordinal
            ) -and
            -not $Path.EndsWith(
                '/',
                [System.StringComparison]::Ordinal
            )
        )
    }

    if ($Path -cmatch '[\\/]$') { return $false }
    if ($Path -cmatch '^[\\/]{2}[?.](?:[\\/]|$)') { return $false }
    $isDriveAbsolute = $Path -cmatch '^[A-Za-z]:[\\/]'
    $isOrdinaryUnc = (
        $Path -cmatch
            '^[\\/]{2}(?![?.](?:[\\/]|$))[^\\/]+[\\/][^\\/]+[\\/]+[^\\/]+(?:[\\/].*)?$'
    )
    if (-not $isDriveAbsolute -and -not $isOrdinaryUnc) { return $false }
    if (
        ($isDriveAbsolute -and $Path.Substring(2).IndexOf(':') -ge 0) -or
        ($isOrdinaryUnc -and $Path.IndexOf(':') -ge 0)
    ) {
        return $false
    }
    if (
        $isOrdinaryUnc -and
        $Path -imatch
            '^[\\/]{2}[^\\/]+[\\/](?:pipe|mailslot)(?:[\\/]|$)'
    ) {
        return $false
    }

    $reservedNamePattern = (
        '^(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|' +
        'COM(?:[1-9]|\u00B9|\u00B2|\u00B3)|' +
        'LPT(?:[1-9]|\u00B9|\u00B2|\u00B3))$'
    )
    foreach ($segment in @($Path -split '[\\/]')) {
        if (-not $segment) { continue }
        if (
            $segment.EndsWith(
                ' ',
                [System.StringComparison]::Ordinal
            ) -or
            $segment.EndsWith(
                '.',
                [System.StringComparison]::Ordinal
            )
        ) {
            return $false
        }
        $baseName = @($segment -split '\.', 2)[0]
        $baseName = $baseName.TrimEnd([char[]]@([char]32))
        if ($baseName -imatch $reservedNamePattern) { return $false }
    }
    return $true
}

function Resolve-BridgeFileSystemPath {
    param(
        [Parameter(Mandatory)]
        [AllowNull()]
        [AllowEmptyString()]
        [string] $Path
    )

    $provider = $null
    $drive = $null
    if ([string]::IsNullOrWhiteSpace($Path)) {
        return [pscustomobject]@{ valid = $false; path = '' }
    }
    try {
        $resolved = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
            $Path,
            [ref]$provider,
            [ref]$drive
        )
    } catch {
        return [pscustomobject]@{ valid = $false; path = '' }
    }

    $isBuiltInFileSystem = (
        $null -ne $provider -and
        $provider.Name -ceq 'FileSystem' -and
        $provider.ModuleName -ceq 'Microsoft.PowerShell.Core' -and
        $provider.ImplementingType -eq
            [Microsoft.PowerShell.Commands.FileSystemProvider]
    )
    if (
        -not $isBuiltInFileSystem -or
        -not (Test-BridgeFullyQualifiedFileSystemPath -Path $resolved)
    ) {
        return [pscustomobject]@{ valid = $false; path = '' }
    }
    try {
        $fullPath = [System.IO.Path]::GetFullPath([string]$resolved)
    } catch {
        return [pscustomobject]@{ valid = $false; path = '' }
    }
    if (-not (Test-BridgeFullyQualifiedFileSystemPath -Path $fullPath)) {
        return [pscustomobject]@{ valid = $false; path = '' }
    }
    return [pscustomobject]@{ valid = $true; path = [string]$fullPath }
}

function Get-BridgeEventGenerationPath {
    param([Parameter(Mandatory)] [string] $Path)

    $candidate = Join-Path (Split-Path -Parent $Path) 'events.generation.json'
    $stream = $null
    try {
        $stream = [System.IO.File]::Open(
            $candidate,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            ([System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete)
        )
        return $candidate
    } catch [System.IO.FileNotFoundException] {
        return ''
    } catch [System.IO.DirectoryNotFoundException] {
        return ''
    } catch {
        # An occupied but unreadable/non-leaf sidecar is configured. Return its
        # path so the canonical token reader emits a structured fail-closed result.
        return $candidate
    } finally {
        if ($null -ne $stream) {
            try { $stream.Dispose() } catch {}
        }
    }
}

function Resolve-BridgeWakeGenerationPath {
    param([string] $Path, [AllowNull()] [AllowEmptyString()] [string] $WakeGenerationPath)

    $log = Resolve-BridgeFileSystemPath -Path $Path
    $wake = Resolve-BridgeFileSystemPath -Path $WakeGenerationPath
    if (-not $log.valid -or -not $wake.valid) { throw 'Invalid wake generation path' }

    . (Join-Path $PSScriptRoot 'BridgeResourceScope.ps1')
    $logPath = Resolve-BridgeUnaliasedPath $log.path
    $wakePath = Resolve-BridgeUnaliasedPath $wake.path
    if ((Split-Path -Parent $logPath) -ceq (Split-Path -Parent $wakePath)) {
        throw 'Wake generation path must be outside the canonical log directory'
    }
    return $wake.path
}

function Read-BridgeEventDelta {
    <#
    .SYNOPSIS
        Reads a bounded stable delta through the canonical C0 reader.
    #>
    param(
        [Parameter(Mandatory)] [AllowNull()] [AllowEmptyString()]
        [string] $Path,
        [AllowNull()] $Cursor = $null,
        [int64] $MaxBytes = 4194304,
        [int] $MaxRows = 10000,
        [switch] $RequireGeneration,
        [AllowNull()] [AllowEmptyString()] [string] $WakeGenerationPath,
        [switch] $SealedReplyHistory,
        [switch] $AllowLargerWakeRow
    )

    $pathResult = Resolve-BridgeFileSystemPath -Path $Path
    if (-not $pathResult.valid) {
        return New-BridgeLogReadResult -Status 'BLOCKED' `
            -Reason 'log_path_invalid' -RequestedOffset 0
    }
    $Path = $pathResult.path
    $useWakeGeneration = $PSBoundParameters.ContainsKey('WakeGenerationPath')
    if ($useWakeGeneration) {
        try {
            $generationPath = Resolve-BridgeWakeGenerationPath -Path $Path -WakeGenerationPath $WakeGenerationPath
        } catch {
            $offset = (Get-BridgeCursorValidation -Cursor $Cursor).offset
            return New-BridgeLogReadResult -Status 'BLOCKED' -Reason 'wake_generation_path_invalid' -RequestedOffset $offset
        }
    } else {
        $generationPath = Get-BridgeEventGenerationPath -Path $Path
    }
    if ($RequireGeneration -and -not $generationPath) {
        $offset = (Get-BridgeCursorValidation -Cursor $Cursor).offset
        return New-BridgeLogReadResult -Status 'BLOCKED' -Reason 'generation_required' -RequestedOffset $offset
    }
    $result = Read-BridgeLogSnapshotDelta -Path $Path -Cursor $Cursor `
        -MaxBytes $MaxBytes -MaxRows $MaxRows -GenerationPath $generationPath -SealedReplyHistory:$SealedReplyHistory
    if ($AllowLargerWakeRow -and $MaxBytes -eq 4MB -and $result.status -ceq 'BLOCKED' -and
        $result.reason -ceq 'record_exceeds_max_bytes') {
        # The optional index uses 4 MiB. Keep a bounded, single-row canonical
        # route for larger wake events, with the original identity-bound cursor.
        $result = Read-BridgeLogSnapshotDelta -Path $Path -Cursor $Cursor `
            -MaxBytes 8MB -MaxRows 1 -GenerationPath $generationPath -SealedReplyHistory:$SealedReplyHistory
    }
    if (-not $useWakeGeneration -and (Get-BridgeEventGenerationPath -Path $Path) -cne $generationPath) {
        return New-BridgeLogReadResult -Status 'RETRY' `
            -Reason 'generation_configuration_changed' `
            -RequestedOffset $result.requested_offset `
            -BytesRead $result.bytes_read `
            -SnapshotLength $result.snapshot_length `
            -ReadCalls $result.read_calls
    }
    return $result
}

function Read-BridgeEventSnapshot {
    <#
    .SYNOPSIS
        Reads one complete full snapshot within explicit byte and row bounds.
    #>
    param(
        [Parameter(Mandatory)] [AllowNull()] [AllowEmptyString()]
        [string] $Path,
        [ValidateRange(1, 268435456)] [int64] $MaxBytes = 67108864,
        [ValidateRange(1, 100000)] [int] $MaxRows = 100000,
        [ValidateRange(1, 67108864)] [int] $PageBytes = 67108864
    )

    # Freeze the first observed EOF. Later appends belong to a later snapshot;
    # all pages retain the canonical identity/generation checks and JSON contract.
    $items = New-Object System.Collections.Generic.List[object]
    $cursor = $null
    $snapshotLength = -1L
    do {
        $offset = if ($null -eq $cursor) { 0L } else { [int64]$cursor.offset }
        $remaining = if ($snapshotLength -lt 0) { $MaxBytes } else { $snapshotLength - $offset }
        $result = Read-BridgeEventDelta -Path $Path -Cursor $cursor `
            -MaxBytes ([Math]::Min($PageBytes, $remaining)) -MaxRows ($MaxRows - $items.Count)
        if ($result.status -in @('BLOCKED','RETRY')) { return $result }
        if ($snapshotLength -lt 0) { $snapshotLength = [int64]$result.snapshot_length }
        $validationBytes = if ($offset -gt 0) { 1L } else { 0L }
        $reachedEnd = ($result.bytes_read - $validationBytes -ge ($snapshotLength - $offset))
        $reason = ''
        if ($snapshotLength -gt $MaxBytes) { $reason = 'snapshot_exceeds_bounds' }
        elseif ($null -eq $result.candidate_cursor) {
            if ($items.Count -eq 0) { return $result }
            $reason = 'snapshot_incomplete'
        }
        elseif ($result.candidate_cursor.offset -lt $snapshotLength -and
            (($result.candidate_cursor.offset -le $offset -and -not $reachedEnd) -or
             $items.Count + @($result.rows).Count -ge $MaxRows)) {
            $reason = 'snapshot_exceeds_bounds'
        }
        if ($reason) {
            return New-BridgeLogReadResult -Status 'BLOCKED' -Reason $reason `
                -RequestedOffset 0 -SnapshotLength $snapshotLength
        }
        foreach ($item in @($result.rows)) { [void]$items.Add($item) }
        $cursor = $result.candidate_cursor
        # An unterminated final row is not durable yet. Preserve the canonical
        # complete-prefix contract and leave its candidate cursor before it.
    } while ($cursor.offset -lt $snapshotLength -and -not $reachedEnd)
    $result.rows = $items.ToArray()
    $result.snapshot_length = $snapshotLength
    return $result
}

function Read-BridgeEventTail {
    <#
    .SYNOPSIS
        Returns at most MaxLines stable rows without reading an unbounded prefix.
    #>
    param(
        [Parameter(Mandatory)] [AllowNull()] [AllowEmptyString()]
        [string] $Path,
        [ValidateRange(1, 100000)] [int] $MaxLines,
        [ValidateRange(1, 67108864)] [int64] $MaxBytes = 67108864
    )

    $pathResult = Resolve-BridgeFileSystemPath -Path $Path
    if (-not $pathResult.valid) {
        return New-BridgeLogReadResult -Status 'BLOCKED' `
            -Reason 'log_path_invalid' -RequestedOffset 0
    }
    $Path = $pathResult.path
    $generationPath = Get-BridgeEventGenerationPath -Path $Path
    $result = & {
        $generation = $null
        if ($generationPath) {
            $generationResult = Read-BridgeGenerationToken -Path $generationPath
            if ($generationResult.status -cne 'OK') {
                return [pscustomobject]@{
                    status = $generationResult.status
                    reason = $generationResult.reason
                    rows = @()
                    candidate_cursor = $null
                }
            }
            $generation = [string]$generationResult.generation
        }

        $stream = $null
        try {
            try {
                $stream = Open-BridgeLogReadStream -Path $Path
            } catch [System.IO.FileNotFoundException] {
                return [pscustomobject]@{
                    status = 'IDLE'; reason = 'log_missing'; rows = @()
                    candidate_cursor = $null
                }
            } catch [System.IO.DirectoryNotFoundException] {
                return [pscustomobject]@{
                    status = 'IDLE'; reason = 'log_missing'; rows = @()
                    candidate_cursor = $null
                }
            } catch {
                return [pscustomobject]@{
                    status = 'RETRY'; reason = 'log_unavailable'; rows = @()
                    candidate_cursor = $null
                }
            }

            try {
                $identity = Get-BridgeLogFileIdentity -Stream $stream
                $snapshotLength = [int64]$stream.Length
            } catch {
                return [pscustomobject]@{
                    status = 'BLOCKED'; reason = 'identity_unavailable'; rows = @()
                    candidate_cursor = $null
                }
            }

            $requested = [int][Math]::Min($snapshotLength, $MaxBytes)
            $windowStart = [int64]($snapshotLength - $requested)
            $precedingIsLf = $false
            $bytes = New-Object byte[] $requested
            $read = 0
            try {
                if ($windowStart -gt 0) {
                    $preceding = New-Object byte[] 1
                    [void]$stream.Seek($windowStart - 1, [System.IO.SeekOrigin]::Begin)
                    $precedingRead = $stream.Read($preceding, 0, 1)
                    if ($precedingRead -ne 1) {
                        return [pscustomobject]@{
                            status = 'RETRY'; reason = 'snapshot_changed'; rows = @()
                            candidate_cursor = $null
                        }
                    }
                    $precedingIsLf = $preceding[0] -eq 10
                }
                [void]$stream.Seek($windowStart, [System.IO.SeekOrigin]::Begin)
                while ($read -lt $requested) {
                    $count = $stream.Read($bytes, $read, $requested - $read)
                    if ($count -le 0) { break }
                    $read += $count
                }
            } catch {
                return [pscustomobject]@{
                    status = 'RETRY'; reason = 'log_io_error'; rows = @()
                    candidate_cursor = $null
                }
            }
            if ($read -ne $requested) {
                return [pscustomobject]@{
                    status = 'RETRY'; reason = 'snapshot_changed'; rows = @()
                    candidate_cursor = $null
                }
            }

            try {
                $afterIdentity = Get-BridgeLogFileIdentity -Stream $stream
                $afterLength = [int64]$stream.Length
            } catch {
                return [pscustomobject]@{
                    status = 'RETRY'; reason = 'snapshot_changed'; rows = @()
                    candidate_cursor = $null
                }
            }
            if ($afterIdentity -cne $identity -or $afterLength -lt $snapshotLength) {
                return [pscustomobject]@{
                    status = 'RETRY'; reason = 'snapshot_changed'; rows = @()
                    candidate_cursor = $null
                }
            }

            if ($generationPath) {
                $afterGeneration = Read-BridgeGenerationToken -Path $generationPath
                if ($afterGeneration.status -cne 'OK') {
                    return [pscustomobject]@{
                        status = $afterGeneration.status
                        reason = $afterGeneration.reason
                        rows = @()
                        candidate_cursor = $null
                    }
                }
                if ($afterGeneration.generation -cne $generation) {
                    return [pscustomobject]@{
                        status = 'RETRY'
                        reason = 'generation_changed_during_read'
                        rows = @()
                        candidate_cursor = $null
                    }
                }
            }

            $selectedStart = -1
            $seenLf = 0
            for ($index = $read - 1; $index -ge 0; $index--) {
                if ($bytes[$index] -ne 10) { continue }
                $seenLf++
                if ($seenLf -ge ($MaxLines + 1)) {
                    $selectedStart = $index + 1
                    break
                }
            }
            if ($seenLf -eq 0) {
                if ($snapshotLength -eq 0) {
                    $cursor = New-BridgeLogCandidateCursor -Offset 0 `
                        -FileIdentity $identity -Generation $generation
                    return [pscustomobject]@{
                        status = 'IDLE'; reason = 'no_rows'; rows = @()
                        candidate_cursor = $cursor
                    }
                }
                if ($windowStart -eq 0) {
                    return [pscustomobject]@{
                        status = 'IDLE'; reason = 'no_rows'; rows = @()
                        candidate_cursor = $null
                    }
                }
                return [pscustomobject]@{
                    status = 'BLOCKED'; reason = 'tail_exceeds_max_bytes'; rows = @()
                    candidate_cursor = $null
                }
            }
            if ($selectedStart -lt 0) {
                if ($windowStart -eq 0) {
                    $selectedStart = 0
                } elseif ($precedingIsLf -and $seenLf -ge $MaxLines) {
                    $selectedStart = 0
                } else {
                    return [pscustomobject]@{
                        status = 'BLOCKED'; reason = 'tail_exceeds_max_bytes'; rows = @()
                        candidate_cursor = $null
                    }
                }
            }

            $offset = [int64]($windowStart + $selectedStart)
            $cursor = New-BridgeLogCandidateCursor -Offset $offset `
                -FileIdentity $identity -Generation $generation
        } finally {
            if ($null -ne $stream) {
                try { $stream.Dispose() } catch {}
            }
        }

        $snapshotBytes = [int64]($snapshotLength - $offset)
        $boundedBytes = [int64][Math]::Min($MaxBytes, $snapshotBytes)
        return Read-BridgeEventDelta -Path $Path -Cursor $cursor `
            -MaxBytes $boundedBytes -MaxRows $MaxLines
    }

    $generationPathAfter = Get-BridgeEventGenerationPath -Path $Path
    if ($generationPathAfter -cne $generationPath) {
        return [pscustomobject]@{
            status = 'RETRY'
            reason = 'generation_configuration_changed'
            rows = @()
            candidate_cursor = $null
        }
    }
    return $result
}

function Read-BridgeIncrementalState {
    param(
        [Parameter(Mandatory)]
        [AllowNull()]
        [AllowEmptyString()]
        [string] $StatePath
    )

    $pathResult = Resolve-BridgeFileSystemPath -Path $StatePath
    if (-not $pathResult.valid) {
        return [pscustomobject]@{
            status = 'BLOCKED'; reason = 'cursor_state_invalid'; cursor = $null
            line_count = $null
        }
    }
    $StatePath = $pathResult.path
    try {
        $stream = $null
        try {
            $stream = [System.IO.File]::Open(
                $StatePath,
                [System.IO.FileMode]::Open,
                [System.IO.FileAccess]::Read,
                ([System.IO.FileShare]::Read -bor [System.IO.FileShare]::Delete)
            )
            $boundedBytes = New-Object byte[] 65537
            $byteCount = 0
            while ($byteCount -lt $boundedBytes.Length) {
                $read = $stream.Read(
                    $boundedBytes,
                    $byteCount,
                    $boundedBytes.Length - $byteCount
                )
                if ($read -eq 0) { break }
                $byteCount += $read
            }
        } finally {
            if ($null -ne $stream) { $stream.Dispose() }
        }
        if ($byteCount -gt 65536) { throw 'cursor state exceeds 64 KiB' }
        if ($byteCount -eq 0) {
            $bytes = [byte[]]@()
        } else {
            $bytes = [byte[]]$boundedBytes[0..($byteCount - 1)]
        }
        if ($bytes.Length -ge 3 -and
            $bytes[0] -eq 239 -and $bytes[1] -eq 187 -and $bytes[2] -eq 191) {
            throw 'cursor state has a UTF-8 BOM'
        }
        $encoding = New-Object System.Text.UTF8Encoding($false, $true)
        $text = $encoding.GetString($bytes)
        if (-not [WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator]::IsValid($text)) {
            throw 'cursor state violates the JSON contract'
        }
        $state = $text | ConvertFrom-Json -ErrorAction Stop
        if (-not (Test-BridgeJsonObject -Value $state)) {
            throw 'cursor state must be an object'
        }
        $cursorProperty = $state.PSObject.Properties['cursor']
        if ($null -ne $cursorProperty) {
            if ($null -eq $cursorProperty.Value) {
                throw 'cursor state contains a null cursor'
            }
            $validation = Get-BridgeCursorValidation -Cursor $cursorProperty.Value
            if (-not $validation.valid) { throw 'cursor state contains an invalid cursor' }
            return [pscustomobject]@{
                status = 'OK'; reason = 'cursor_available'
                cursor = $cursorProperty.Value; line_count = $null
            }
        }
        $lineProperty = $state.PSObject.Properties['line_count']
        if ($null -ne $lineProperty -and
            ($lineProperty.Value -is [int] -or $lineProperty.Value -is [long])) {
            $lineCount = [int64]$lineProperty.Value
            if ($lineCount -lt 0 -or $lineCount -gt 100000) {
                throw 'legacy line cursor is outside the supported range'
            }
            return [pscustomobject]@{
                status = 'LEGACY'; reason = 'legacy_line_cursor'
                cursor = $null; line_count = $lineCount
            }
        }
        throw 'cursor state has no supported cursor'
    } catch [System.IO.FileNotFoundException] {
        return [pscustomobject]@{
            status = 'MISSING'; reason = 'state_missing'; cursor = $null
            line_count = $null
        }
    } catch [System.IO.DirectoryNotFoundException] {
        return [pscustomobject]@{
            status = 'MISSING'; reason = 'state_missing'; cursor = $null
            line_count = $null
        }
    } catch {
        return [pscustomobject]@{
            status = 'BLOCKED'; reason = 'cursor_state_invalid'; cursor = $null
            line_count = $null
        }
    }
}

function Commit-BridgeIncrementalStateFile {
    param(
        [Parameter(Mandatory)] [string] $TemporaryPath,
        [Parameter(Mandatory)] [string] $StatePath,
        [Parameter(Mandatory)] [bool] $StateExisted,
        [Parameter(Mandatory)] [string] $BackupPath
    )

    if ($StateExisted) {
        [System.IO.File]::Replace($TemporaryPath, $StatePath, $BackupPath)
        return
    }
    [System.IO.File]::Move($TemporaryPath, $StatePath)
}

function Write-BridgeIncrementalState {
    param(
        [Parameter(Mandatory)] [AllowNull()] [AllowEmptyString()]
        [string] $StatePath,
        [Parameter(Mandatory)] $Cursor,
        [hashtable] $Metadata = @{}
    )

    $pathResult = Resolve-BridgeFileSystemPath -Path $StatePath
    if (-not $pathResult.valid) {
        throw 'refusing to persist a bridge cursor to an invalid state path'
    }
    $StatePath = $pathResult.path
    if ($null -eq $Cursor) { throw 'refusing to persist a null bridge cursor' }
    $validation = Get-BridgeCursorValidation -Cursor $Cursor
    if (-not $validation.valid) { throw 'refusing to persist an invalid bridge cursor' }
    $stateExisted = $false
    try {
        $stateAttributes = [System.IO.File]::GetAttributes($StatePath)
        if (($stateAttributes -band [System.IO.FileAttributes]::Directory) -ne 0) {
            throw 'refusing to persist a bridge cursor to a non-leaf state path'
        }
        $stateExisted = $true
    } catch [System.IO.FileNotFoundException] {
        # An absent state file is the normal first-write case.
    } catch [System.IO.DirectoryNotFoundException] {
        # A missing parent is created below.
    }
    $parent = Split-Path -Parent $StatePath
    if ($parent -and -not (Test-Path -LiteralPath $parent -PathType Container)) {
        [void](New-Item -ItemType Directory -Path $parent -Force -ErrorAction Stop)
    }
    $document = [ordered]@{
        schema_version = 2
        cursor = $Cursor
        updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
        metadata = $Metadata
    }
    $json = $document | ConvertTo-Json -Depth 12 -Compress
    $tmp = "$StatePath.tmp.$PID.$([guid]::NewGuid().ToString('N'))"
    $backup = "$StatePath.backup.$PID.$([guid]::NewGuid().ToString('N'))"
    $encoding = New-Object System.Text.UTF8Encoding($false)
    try {
        [System.IO.File]::WriteAllText($tmp, $json, $encoding)
        Commit-BridgeIncrementalStateFile -TemporaryPath $tmp `
            -StatePath $StatePath -StateExisted $stateExisted `
            -BackupPath $backup
    } finally {
        if (Test-Path -LiteralPath $tmp -PathType Leaf) {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $backup -PathType Leaf) {
            Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
        }
    }
}

function Resolve-BridgeCursorForLineCount {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [ValidateRange(0, 100000)]
        [int64] $LineCount
    )

    $cursor = $null
    $remaining = $LineCount
    if ($remaining -eq 0) { return $null }
    while ($remaining -gt 0) {
        $rows = [int][Math]::Min($remaining, 100000)
        $result = Read-BridgeEventDelta -Path $Path -Cursor $cursor `
            -MaxBytes 67108864 -MaxRows $rows
        if ($result.status -cne 'OK') {
            throw "cannot migrate legacy bridge cursor: $($result.reason)"
        }
        $cursor = $result.candidate_cursor
        $remaining -= @($result.rows).Count
        if ($remaining -gt 0 -and
            $result.candidate_cursor.offset -ge $result.snapshot_length) {
            throw 'cannot migrate legacy bridge cursor: requested line does not exist'
        }
    }
    return $cursor
}
