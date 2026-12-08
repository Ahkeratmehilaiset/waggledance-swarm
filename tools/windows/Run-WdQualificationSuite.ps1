#requires -Version 5.1
<#
.SYNOPSIS
    Tracked Windows qualification runner. The historical audit copy stays untouched.

.DESCRIPTION
    Same tuple contract as the 2026-11-15 audit runner: verify the interpreter,
    hook and material bytes, start pytest with redirected output, drain both
    pipes, then keep the historical exit rules.

    While that child is alive, renew only the supplied claim id for the supplied
    owner. Renewal rewrites that claim's heartbeat and expiry from its existing
    lease_seconds. It does not change lease_seconds, does not write a session
    heartbeat, and does not recreate a missing claim. A dead child, a recycled
    pid, or a lost owner stops renewal. The pytest exit code is unchanged.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('RED', 'FOCUSED', 'FULL')]
    [string] $Phase,
    [Parameter(Mandatory)] [string] $RunLabel,
    [Parameter(Mandatory)] [string] $TupleFile,
    [Parameter(Mandatory)] [string] $ClaimTaskId,
    [Parameter(Mandatory)] [string] $OwnerSessionId,
    [Parameter(Mandatory)] [string] $OwnerToken,
    [string] $RuntimeRoot = '',
    [string] $BridgeBin = '',
    [ValidateRange(1, 60)] [int] $RenewIntervalSeconds = 30
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$tuplePath = if ([IO.Path]::IsPathRooted($TupleFile)) {
    $TupleFile
} else {
    Join-Path $PSScriptRoot $TupleFile
}
$artifactDir = Split-Path -Parent $tuplePath
$tuple = Get-Content -LiteralPath $tuplePath -Raw -Encoding UTF8 | ConvertFrom-Json
$repo = [string]$tuple.repo
$metaPath = Join-Path $artifactDir ($RunLabel + '.json')
$stdoutPath = Join-Path $artifactDir ($RunLabel + '.stdout.log')
$stderrPath = Join-Path $artifactDir ($RunLabel + '.stderr.log')
$runningPath = Join-Path $artifactDir ($RunLabel + '.running.json')
$hookReport = Join-Path ([string]$tuple.hook_audit) ($RunLabel.ToLowerInvariant() + '.jsonl')

if ((Test-Path -LiteralPath $metaPath) -or
    (Test-Path -LiteralPath $hookReport) -or
    (Test-Path -LiteralPath ([string]$tuple.basetemp))) {
    throw 'Prior invocation requires reconciliation'
}
if ((Get-FileHash -LiteralPath ([string]$tuple.python) -Algorithm SHA256).Hash.ToLowerInvariant() -cne
    [string]$tuple.python_sha256) {
    throw 'Interpreter changed'
}
if ((Get-FileHash -LiteralPath ([string]$tuple.hook_path) -Algorithm SHA256).Hash.ToLowerInvariant() -cne
    [string]$tuple.hook_sha256) {
    throw 'D15 hook changed'
}

$files = @()
foreach ($relative in @($tuple.material_files)) {
    if (-not $relative) { continue }
    $materialPath = Join-Path $repo ([string]$relative)
    $files += [ordered]@{
        relative = [string]$relative
        bytes    = (Get-Item -LiteralPath $materialPath).Length
        sha256   = (Get-FileHash -LiteralPath $materialPath -Algorithm SHA256).Hash.ToLowerInvariant()
    }
}
foreach ($file in $files) {
    $expected = $tuple.expected_hashes.PSObject.Properties[$file.relative]
    if ($expected -and $file.sha256 -cne [string]$expected.Value) {
        throw 'Material bytes changed before test'
    }
}
if ($Phase -ceq 'FULL' -and ((@($tuple.test_paths) -join ',') -cne 'tests')) {
    throw 'Full suite must target all tests'
}

if (-not $RuntimeRoot) { $RuntimeRoot = [string]$env:AGENT_BRIDGE_RUNTIME_ROOT }
if (-not $RuntimeRoot) { throw 'RuntimeRoot is required' }
if (-not $BridgeBin) {
    $repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    $BridgeBin = Join-Path $repoRoot '.agent-bridge\bin'
}
$heartbeat = Join-Path $BridgeBin 'ClaimLeaseHeartbeat.ps1'
if (-not (Test-Path -LiteralPath $heartbeat -PathType Leaf)) {
    throw "ClaimLeaseHeartbeat.ps1 not found at $heartbeat"
}
. $heartbeat
$identity = [pscustomobject]@{
    owner_session_id   = $OwnerSessionId
    owner_token_sha256 = (Get-BridgeSha256Hex -Value $OwnerToken)
}

function Test-WdSameChild {
    param(
        [Parameter(Mandatory)] [System.Diagnostics.Process] $Child,
        [Parameter(Mandatory)] [datetime] $StartUtc
    )
    if ($Child.HasExited) { return $false }
    try {
        $live = Get-Process -Id $Child.Id -ErrorAction Stop
    } catch {
        return $false
    }
    if ($live.HasExited) { return $false }
    $seen = $live.StartTime.ToUniversalTime()
    return ([Math]::Abs(($seen - $StartUtc).TotalSeconds) -le 1)
}

function Update-WdOneClaimLease {
    <# Renew one task id. Does not change lease_seconds or touch another claim. #>
    param(
        [Parameter(Mandatory)] [string] $Root,
        [Parameter(Mandatory)] [string] $TaskId,
        [Parameter(Mandatory)] $Identity,
        [Parameter(Mandatory)] [System.Diagnostics.Process] $Child,
        [Parameter(Mandatory)] [datetime] $StartUtc
    )
    $claimsDir = Get-BridgeClaimsDir -Root $Root
    if (-not (Test-Path -LiteralPath $claimsDir -PathType Container)) { return 'missing' }
    $matched = @()
    foreach ($file in @(Get-ChildItem -LiteralPath $claimsDir -Filter '*.json' -File -ErrorAction SilentlyContinue)) {
        try {
            $found = Get-Content -Raw -LiteralPath $file.FullName -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
        } catch { continue }
        if ($found.PSObject.Properties['task_id'] -and [string]$found.task_id -ceq $TaskId) {
            $matched += $file.FullName
        }
    }
    if ($matched.Count -eq 0) { return 'missing' }
    if ($matched.Count -gt 1) { return 'ambiguous' }
    $path = $matched[0]
    if (-not (Test-WdSameChild -Child $Child -StartUtc $StartUtc)) { return 'child_gone' }

    try {
        $rootMutex = Enter-BridgeQueueRootMutex -Root $Root
    } catch {
        $enterMessage = [string]$_.Exception.Message
        if ($enterMessage.StartsWith('runtime-root queue mutex busy: ', [StringComparison]::Ordinal) -or
            $enterMessage.StartsWith('runtime-root queue mutex was abandoned by a holder', [StringComparison]::Ordinal)) {
            return 'root_busy'
        }
        throw
    }
    $done = $false
    $result = 'renewed'
    try {
        $lock = Enter-BridgeClaimLock -ClaimPath $path
        if ($null -eq $lock) {
            $result = 'lock_busy'
        } else {
            try {
                if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
                    $result = 'missing'
                } elseif (-not (Test-WdSameChild -Child $Child -StartUtc $StartUtc)) {
                    $result = 'child_gone'
                } else {
                    $claim = Get-Content -Raw -LiteralPath $path -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
                    if ([string]$claim.task_id -cne $TaskId) {
                        $result = 'missing'
                    } elseif (-not (Test-BridgeClaimOwner -Claim $claim -Identity $Identity)) {
                        $result = 'lost_ownership'
                    } else {
                        $leaseSeconds = 0
                        $hasLease = $claim.PSObject.Properties['lease_seconds'] -and
                            [int]::TryParse([string]$claim.lease_seconds, [ref]$leaseSeconds) -and
                            $leaseSeconds -gt 0
                        if (-not $hasLease) {
                            $result = 'no_lease'
                        } else {
                            $nowUtc = (Get-Date).ToUniversalTime()
                            $claim | Add-Member -NotePropertyName last_heartbeat_utc -NotePropertyValue $nowUtc.ToString('o') -Force
                            $claim | Add-Member -NotePropertyName claim_lease_expires_utc `
                                -NotePropertyValue $nowUtc.AddSeconds($leaseSeconds).ToString('o') -Force
                            $encoding = New-Object System.Text.UTF8Encoding($false)
                            $tmp = "$path.tmp.$PID.$([guid]::NewGuid().ToString('N'))"
                            $backup = "$path.bak.$PID.$([guid]::NewGuid().ToString('N'))"
                            try {
                                [IO.File]::WriteAllText(
                                    $tmp,
                                    ((ConvertTo-BridgeIsoTimestamps -Object $claim) | ConvertTo-Json -Depth 8),
                                    $encoding)
                                [IO.File]::Replace($tmp, $path, $backup)
                            } catch [System.IO.FileNotFoundException] {
                                $result = 'missing'
                            } catch {
                                Write-Warning ("claim lease bump failed for {0}: {1}" -f (Split-Path -Leaf $path), $_.Exception.Message)
                                $result = 'write_failed'
                            } finally {
                                Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
                                Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
                            }
                        }
                    }
                }
            } finally {
                Exit-BridgeClaimLock -Lock $lock
            }
        }
        $done = $true
        return $result
    } finally {
        Exit-BridgeQueueRootMutex -Mutex $rootMutex -Completed:$done
    }
}

$info = New-Object System.Diagnostics.ProcessStartInfo
$info.FileName = [string]$tuple.python
$quotedTests = @(@($tuple.test_paths) | ForEach-Object { '"' + (Join-Path $repo ([string]$_)) + '"' }) -join ' '
$info.Arguments = '-B -u -m pytest -q -p no:cacheprovider ' + $quotedTests +
    ' --rootdir "' + $repo + '" --basetemp "' + [string]$tuple.basetemp + '"'
$info.WorkingDirectory = $repo
$info.UseShellExecute = $false
$info.CreateNoWindow = $true
$info.RedirectStandardOutput = $true
$info.RedirectStandardError = $true
$info.EnvironmentVariables['PYTEST_ADDOPTS'] = [string]$tuple.pytest_addopts
$info.EnvironmentVariables['PYTHONPATH'] = [string]$tuple.pythonpath
$info.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'
$info.EnvironmentVariables['WD_D15_HOOK_REPORT'] = $hookReport

$child = New-Object System.Diagnostics.Process
$child.StartInfo = $info
$start = [datetime]::UtcNow.ToString('o')
if (-not $child.Start()) { throw 'Pytest failed to start' }
$childStart = $null
for ($attempt = 0; $attempt -lt 20 -and $null -eq $childStart; $attempt++) {
    try { $childStart = $child.StartTime.ToUniversalTime() } catch { Start-Sleep -Milliseconds 50 }
}
if ($null -eq $childStart) { throw 'Pytest child start time was not readable' }

$outFile = $null
$errFile = $null
$renewCount = 0
$renewStop = $null
$lastRenewUtc = ''
try {
    $outFile = New-Object IO.FileStream($stdoutPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read)
    $errFile = New-Object IO.FileStream($stderrPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read)
    $stdoutTask = $child.StandardOutput.BaseStream.CopyToAsync($outFile)
    $stderrTask = $child.StandardError.BaseStream.CopyToAsync($errFile)
    $running = [ordered]@{
        schema                  = 'wd.owned-local-test-run.v1'
        phase                   = $Phase
        run_label               = $RunLabel
        started_utc             = $start
        runner_pid              = $PID
        child_pid               = $child.Id
        child_process_start_utc = $childStart.ToString('o')
        runner_sha256           = (Get-FileHash -LiteralPath $PSCommandPath -Algorithm SHA256).Hash.ToLowerInvariant()
        tuple_sha256            = (Get-FileHash -LiteralPath $tuplePath -Algorithm SHA256).Hash.ToLowerInvariant()
        command                 = @($info.FileName, $info.Arguments)
        cwd                     = $repo
        tuple                   = $TupleFile
        material_files          = $files
        stdout                  = $stdoutPath
        stderr                  = $stderrPath
        hook_report             = $hookReport
        status                  = 'RUNNING_NOT_COMPLETION'
        claim_task_id           = $ClaimTaskId
        owner_session_id        = $OwnerSessionId
    }
    [IO.File]::WriteAllText($runningPath, ($running | ConvertTo-Json -Depth 15), (New-Object Text.UTF8Encoding($false)))

    $stopReasons = @('lost_ownership', 'missing', 'ambiguous', 'no_lease', 'child_gone')
    $nextRenew = [datetime]::UtcNow
    while (-not $child.HasExited) {
        if ([datetime]::UtcNow -ge $nextRenew) {
            if (-not (Test-WdSameChild -Child $child -StartUtc $childStart)) {
                $renewStop = 'child_exited'
                break
            }
            $outcome = Update-WdOneClaimLease -Root $RuntimeRoot -TaskId $ClaimTaskId -Identity $identity `
                -Child $child -StartUtc $childStart
            if ($outcome -eq 'renewed') {
                $renewCount++
                $lastRenewUtc = (Get-Date).ToUniversalTime().ToString('o')
            } elseif ($stopReasons -contains $outcome) {
                $renewStop = $outcome
                break
            }
            $nextRenew = [datetime]::UtcNow.AddSeconds($RenewIntervalSeconds)
        }
        [void]$child.WaitForExit(250)
    }
    if (-not $renewStop) { $renewStop = 'child_exited' }
    if (-not $child.HasExited) { [void]$child.WaitForExit() }
    [void]$stdoutTask.GetAwaiter().GetResult()
    [void]$stderrTask.GetAwaiter().GetResult()
} finally {
    if ($null -ne $outFile) { $outFile.Dispose() }
    if ($null -ne $errFile) { $errFile.Dispose() }
    if (-not $child.HasExited) {
        try { $child.Kill() } catch {}
    }
}

$stdout = [IO.File]::ReadAllText($stdoutPath)
$stderr = [IO.File]::ReadAllText($stderrPath)
$code = $child.ExitCode
$child.Dispose()
$end = [datetime]::UtcNow.ToString('o')
$utf8 = New-Object Text.UTF8Encoding($false)
$summary = @()
if (Test-Path -LiteralPath $hookReport -PathType Leaf) {
    $summary = @(Get-Content -LiteralPath $hookReport | ForEach-Object { $_ | ConvertFrom-Json } |
        Where-Object { $_.kind -ceq 'summary' })
}
$metadata = [ordered]@{
    phase              = $Phase
    started_utc        = $start
    ended_utc          = $end
    exit_code          = $code
    command            = @($info.FileName, $info.Arguments)
    cwd                = $repo
    head               = [string]$tuple.head
    test_paths         = @($tuple.test_paths)
    tuple              = $TupleFile
    pytest_addopts     = [string]$tuple.pytest_addopts
    pythonpath         = [string]$tuple.pythonpath
    hook_path          = [string]$tuple.hook_path
    hook_sha256        = [string]$tuple.hook_sha256
    hook_report        = $hookReport
    hook_summary       = $summary
    material_files     = $files
    stdout             = $stdoutPath
    stderr             = $stderrPath
    claim_task_id      = $ClaimTaskId
    owner_session_id   = $OwnerSessionId
    renew_count        = $renewCount
    renew_stop         = $renewStop
    last_renew_utc     = $lastRenewUtc
}
[IO.File]::WriteAllText($metaPath, ($metadata | ConvertTo-Json -Depth 15), $utf8)
($stdout -split "\r?\n" | Select-Object -Last 18) -join [Environment]::NewLine
$stderr
[ordered]@{
    phase            = $Phase
    exit_code        = $code
    started_utc      = $start
    ended_utc        = $end
    hook_summary     = $summary
    meta             = $metaPath
    renew_count      = $renewCount
    renew_stop       = $renewStop
    claim_task_id    = $ClaimTaskId
    owner_session_id = $OwnerSessionId
} | ConvertTo-Json -Depth 8 -Compress
if ($summary.Count -ne 1 -or $summary[0].refused -ne 0) {
    throw 'Hook refusal or missing summary: not SUT evidence'
}
if ($Phase -ceq 'RED') {
    if ($code -ne 1 -or $stdout -notmatch '\d+ failed') { throw 'Expected RED missing' }
} elseif ($code -ne 0) {
    throw 'Tests failed; not GREEN'
}
