#requires -Version 5.1
<#
.SYNOPSIS
    Bootstrap a Claude/Codex bridge session after reboot.

.DESCRIPTION
    Creates the shared bridge runtime root, sets the process
    AGENT_BRIDGE_RUNTIME_ROOT and AGENT_BRIDGE_RUN_ID variables, moves to
    the repo root, and emits a liveness/active event.

    Dot-source this script from a new agent shell so the environment variables
    remain available to Claude Code or Codex after the script returns:

      . .\.agent-bridge\bin\Start-AgentBridgeSession.ps1 -Agent codex

    An indexed watcher takes all five Wake parameters. Bootstrap waits for
    its startup marker after the lease and canonical cursor checks. The
    optional publication can still be building when the watcher is ready.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateScript({ $_ -cmatch '^[a-z][a-z0-9_-]{1,32}$' })]
    [string] $Agent,

    [string] $RuntimeRoot = 'C:\Python\project2-master\.agent-bridge',
    [string] $RepoRoot = '',
    [string] $RunId = '',
    [string] $Role = '',
    [string] $AgentUuid = '',
    [string[]] $Capabilities = @(),

    [switch] $SkipBridgeRead,
    [switch] $SkipLiveness,
    [switch] $SkipGitStatus,
    [switch] $SkipWakeWatcher,
    [switch] $SkipHeartbeatJob,
    [switch] $RequireDedicatedWorktree,
    [string] $PrimaryRepoRoot = 'C:\Python\project2-master',

    [string] $WakeFleetDirectory,
    [string] $WakeLaneDirectory,
    [string] $WakeFleetRunId,
    [string] $WakeLogGeneration,
    [string] $WakeSessionGeneration,
    [ValidatePattern('\A[0-9A-Fa-f]{64}\z')][string] $WakeFleetRecordSha256
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$wakeEnabled = $env:WAGGLE_BRIDGE_WAKE_ENABLED -ne '0'
$watchOptions = @{}
if (-not $SkipWakeWatcher -and $wakeEnabled) {
    $wakeNames = @('WakeFleetDirectory', 'WakeLaneDirectory', 'WakeFleetRunId',
        'WakeLogGeneration', 'WakeSessionGeneration')
    foreach ($name in $wakeNames) {
        if ($PSBoundParameters.ContainsKey($name)) { $watchOptions[$name] = $PSBoundParameters[$name] }
    }
    if ($watchOptions.Count -gt 0 -and ($watchOptions.Count -ne $wakeNames.Count -or
        @($watchOptions.Values | Where-Object { [string]::IsNullOrWhiteSpace($_) }).Count -gt 0)) {
        throw 'Indexed wake watcher requires all five Wake parameters'
    }
    if ($PSBoundParameters.ContainsKey('WakeFleetRecordSha256')) {
        if (!$watchOptions.Count) { throw 'Fleet record hash requires indexed wake parameters' }
        $watchOptions.WakeFleetRecordSha256 = $WakeFleetRecordSha256
    }
}
$indexedWake = $watchOptions.Count -gt 0
$requireWakeReady = $indexedWake -or ![string]::IsNullOrWhiteSpace($env:WD_PAIRED_WAKE_RUN_ID)

$sessionIdentity = Join-Path $PSScriptRoot 'AgentBridgeSessionIdentity.ps1'
. $sessionIdentity
Assert-AgentBridgeSessionIdentity -RequestedAgent $Agent

function Resolve-FullPath {
    param([Parameter(Mandatory)] [string] $Path)
    return [System.IO.Path]::GetFullPath($Path)
}

$bridgeRoot = Split-Path -Parent $PSScriptRoot
if (-not $RepoRoot) {
    $RepoRoot = Split-Path -Parent $bridgeRoot
}

$repoFull = Resolve-FullPath $RepoRoot
$runtimeFull = Resolve-FullPath $RuntimeRoot
$primaryRepoFull = Resolve-FullPath $PrimaryRepoRoot

if (-not (Test-Path -LiteralPath $repoFull -PathType Container)) {
    throw "repo root does not exist: $repoFull"
}
if (-not (Test-Path -LiteralPath (Join-Path $repoFull '.git'))) {
    throw "repo root has no .git; refusing bridge bootstrap: $repoFull"
}

$repoDrive = [System.IO.Path]::GetPathRoot($repoFull)
if ($repoDrive -and $repoDrive.TrimEnd('\') -ne 'C:') {
    throw "repo root must be on persistent C: drive: $repoFull"
}

$isDedicatedWorktree = -not $repoFull.TrimEnd('\').Equals(
    $primaryRepoFull.TrimEnd('\'),
    [System.StringComparison]::OrdinalIgnoreCase
)
if ($RequireDedicatedWorktree -and -not $isDedicatedWorktree) {
    throw ((
        "dedicated agent worktree required; refusing to bootstrap in primary shared repo: {0}. " +
        "Create one with .\.agent-bridge\bin\New-AgentBridgeWorktree.ps1 first."
    ) -f $repoFull)
}

$runtimeDirs = @(
    $runtimeFull,
    (Join-Path $runtimeFull 'shared'),
    (Join-Path $runtimeFull 'work_queue'),
    (Join-Path $runtimeFull 'outbox'),
    (Join-Path $runtimeFull "outbox\$Agent"),
    (Join-Path $runtimeFull 'inbox'),
    (Join-Path $runtimeFull "inbox\$Agent")
)
foreach ($dir in $runtimeDirs) {
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
        [void](New-Item -ItemType Directory -Path $dir -Force -ErrorAction Stop)
    }
}

if (-not $RunId) {
    $stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
    $RunId = "$Agent-$stamp"
}

if ($Role -and $Role -notmatch '^[a-z][a-z0-9_-]{1,32}$') {
    throw "role must match ^[a-z][a-z0-9_-]{1,32}$"
}
if ($AgentUuid -and $AgentUuid -notmatch '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$') {
    throw "agent_uuid must be a UUID"
}
$Capabilities = @(
    @($Capabilities) |
        ForEach-Object { [string]$_ -split '[,;]' } |
        ForEach-Object { $_.Trim() } |
        Where-Object { $_ }
)
foreach ($capability in @($Capabilities)) {
    if ($capability -notmatch '^[a-z][a-z0-9_.:-]{1,64}$') {
        throw "capability must match ^[a-z][a-z0-9_.:-]{1,64}$"
    }
}

$env:AGENT_BRIDGE_RUNTIME_ROOT = $runtimeFull
$env:AGENT_BRIDGE_AGENT = $Agent
$env:AGENT_BRIDGE_RUN_ID = $RunId
$env:AGENT_BRIDGE_SESSION_ID = $RunId
$claimOwner = Initialize-AgentBridgeClaimOwnerContext -SessionId $RunId
if ($Role) { $env:AGENT_BRIDGE_ROLE = $Role }
if ($AgentUuid) { $env:AGENT_BRIDGE_AGENT_UUID = $AgentUuid }
if (@($Capabilities).Count -gt 0) {
    $env:AGENT_BRIDGE_CAPABILITIES = ((@($Capabilities)) -join ',')
}

Set-Location -LiteralPath $repoFull

$gitBranch = ''
if (-not $SkipGitStatus) {
    try {
        $gitBranch = (& git branch --show-current 2>$null)
        if ($LASTEXITCODE -ne 0) { $gitBranch = '' }
    } catch {
        $gitBranch = ''
    }
}

# Drain only the isolated accepted-v1 queue before emitting liveness or
# deciding whether incoming work already has a canonical received ACK. The
# helper has no legacy-bulk fallback and processes each hash-bound leaf alone.
$acceptedDrain = Join-Path $PSScriptRoot 'Drain-AcceptedBridgeQueue.ps1'
if (Test-Path -LiteralPath $acceptedDrain -PathType Leaf) {
    try {
        $acceptedDrainSummary = (& $acceptedDrain `
            -BridgeRoot $runtimeFull -ReceiptJson -HonorReplayBackoff) |
            ConvertFrom-Json -ErrorAction Stop
        if ([int64]$acceptedDrainSummary.failed -gt 0) {
            throw "accepted-v1 drain failed for $($acceptedDrainSummary.failed) WAL(s)"
        }
    } catch {
        Write-Warning (
            'Start-AgentBridgeSession: accepted-v1 drain retained queued WALs: ' +
            $_.Exception.Message
        )
    }
} else {
    Write-Warning "Start-AgentBridgeSession: accepted-v1 drain helper missing: $acceptedDrain"
}

if (-not $SkipLiveness) {
    $sendLiveness = Join-Path $PSScriptRoot 'Send-Liveness.ps1'
    & $sendLiveness `
        -Agent $Agent `
        -State active `
        -TaskId "$Agent-session-bootstrap-$((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd'))" `
        -Message "$Agent session bootstrapped; runtime_root=$runtimeFull; repo_root=$repoFull; dedicated_worktree=$isDedicatedWorktree" `
        -Role $Role `
        -AgentUuid $AgentUuid `
        -Capabilities $Capabilities |
        Out-Null
}

if (-not $SkipBridgeRead) {
    $readBridge = Join-Path $PSScriptRoot 'Read-AgentBridge.ps1'
    $bridgeStatus = Join-Path $PSScriptRoot 'Get-AgentBridgeStatus.ps1'
    & $readBridge -Agent $Agent -ShowClaims -Tail 80
    & $bridgeStatus -MaxUnresolved 15
}

function Stop-AgentBridgeExistingJob {
    param(
        [Parameter(Mandatory)] [string] $Name,
        [Parameter(Mandatory)] [string] $EnvName
    )

    $jobsById = @{}
    $envJobId = [Environment]::GetEnvironmentVariable($EnvName, 'Process')
    if ($envJobId -and $envJobId -match '^\d+$') {
        try {
            $job = Get-Job -Id ([int]$envJobId) -ErrorAction SilentlyContinue
            if ($job -and $job.Name -eq $Name) {
                $jobsById[[int]$job.Id] = $job
            }
        } catch {}
    }

    foreach ($job in @(Get-Job -Name $Name -ErrorAction SilentlyContinue)) {
        $jobsById[[int]$job.Id] = $job
    }

    foreach ($job in @($jobsById.Values)) {
        try {
            Stop-Job -Job $job -ErrorAction SilentlyContinue
            Remove-Job -Job $job -Force -ErrorAction SilentlyContinue
        } catch {
            Write-Warning "Start-AgentBridgeSession: could not replace existing job '$($job.Name)' id=$($job.Id): $($_.Exception.Message)"
        }
    }

    if ($jobsById.Count -gt 0) {
        Remove-Item -Path ("Env:{0}" -f $EnvName) -ErrorAction SilentlyContinue
    }
}

# R23.0: launch the wake-on-event watcher as a background job so the
# agent's polling loop can react in <2 s instead of waiting on its own
# cadence. Honors $env:WAGGLE_BRIDGE_WAKE_ENABLED=0 as a kill switch
# (Watch-Bridge.ps1 short-circuits on that). The job is recorded in
# $env:AGENT_BRIDGE_WAKE_JOB so the agent shell can stop it on exit.
$wakeJobId = ''
$wakeReady = $null
if ((-not $SkipWakeWatcher) -and $wakeEnabled) {
    $watchScript = Join-Path $PSScriptRoot 'Watch-Bridge.ps1'
    if (Test-Path -LiteralPath $watchScript -PathType Leaf) {
        $wakeJob = $null
        $wakeReadyPath = $null
        try {
            $wakeJobName = "agent-bridge-watcher-$Agent"
            if ($env:WD_PAIRED_WAKE_RUN_ID) {
                if (@(Get-Job -Name $wakeJobName -ErrorAction SilentlyContinue |
                        Where-Object { $_.State -notin 'Stopped','Completed','Failed' }).Count) {
                    throw 'Paired wake has an existing session watcher job'
                }
            } else {
                Stop-AgentBridgeExistingJob -Name $wakeJobName -EnvName 'AGENT_BRIDGE_WAKE_JOB'
            }
            if ($indexedWake -and [string]::IsNullOrEmpty($env:WD_PAIRED_WAKE_RUN_ID)) {
                $wakeAnchor = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
                if ($wakeAnchor -notmatch '\A[0-9a-f]{64}\z' -or
                    [string]$env:WD_BRIDGE_BUNDLE_ROOT -notmatch '\A[A-Za-z]:[\\/]') {
                    throw 'Indexed wake requires a launcher bundle and external manifest anchor'
                }
                $wakeBundle = [IO.Path]::GetFullPath($env:WD_BRIDGE_BUNDLE_ROOT).TrimEnd('\')
                if ($PSScriptRoot -ine (Join-Path $wakeBundle 'tools-bootstrap/.agent-bridge/bin') -or
                    $env:WD_BRIDGE_PYTHON_WRAPPER -ine (Join-Path $wakeBundle 'Invoke-WdBridgePython.ps1')) {
                    throw 'Indexed wake requires the installed watcher and bridge wrapper'
                }
                $wakeManifestPath = Join-Path $wakeBundle 'deployment-manifest.json'
                $wakeRelative = 'tools-bootstrap/.agent-bridge/bin/Watch-Bridge.ps1'
                $wakeManifestStream = [IO.File]::Open($wakeManifestPath, 'Open', 'Read', 'Read')
                try {
                    $wakeManifestSize = $wakeManifestStream.Length
                    if ($wakeManifestSize -lt 1 -or $wakeManifestSize -gt 4194304) {
                        throw 'Invalid indexed wake manifest size'
                    }
                    $wakeManifestBytes = New-Object byte[] ([int]$wakeManifestSize)
                    $wakeManifestRead = 0
                    while ($wakeManifestRead -lt $wakeManifestBytes.Length) {
                        $wakeManifestCount = $wakeManifestStream.Read(
                            $wakeManifestBytes, $wakeManifestRead, $wakeManifestBytes.Length - $wakeManifestRead)
                        if ($wakeManifestCount -le 0) { throw 'Truncated indexed wake manifest' }
                        $wakeManifestRead += $wakeManifestCount
                    }
                    if ($wakeManifestRead -ne $wakeManifestSize) { throw 'Truncated indexed wake manifest' }
                    $wakeManifestSha = [Security.Cryptography.SHA256]::Create()
                    try { $wakeManifestHash = [BitConverter]::ToString($wakeManifestSha.ComputeHash($wakeManifestBytes)).Replace('-', '') }
                    finally { $wakeManifestSha.Dispose() }
                    if ($wakeManifestHash -ine $wakeAnchor) { throw 'Indexed wake manifest anchor mismatch' }
                    $wakeManifest = ([Text.UTF8Encoding]::new($false, $true).GetString($wakeManifestBytes).TrimStart([char]0xFEFF)) | ConvertFrom-Json
                    if ($wakeManifest.schema_version -ne 1 -or $wakeManifest.files -isnot [pscustomobject]) {
                        throw 'Invalid indexed wake deployment manifest'
                    }
                    $wakePin = $wakeManifest.files.PSObject.Properties[$wakeRelative]
                    if ($null -eq $wakePin -or $wakePin.Value -isnot [string]) {
                        throw "Indexed wake pin mismatch for $wakeRelative"
                    }
                    $wakeGate = [IO.File]::Open($watchScript, 'Open', 'Read', 'Read')
                    try {
                        $wakeScriptSha = [Security.Cryptography.SHA256]::Create()
                        try { $wakeScriptHash = [BitConverter]::ToString($wakeScriptSha.ComputeHash($wakeGate)).Replace('-', '') }
                        finally { $wakeScriptSha.Dispose() }
                        if ($wakeScriptHash -ine $wakePin.Value) { throw "Indexed wake pin mismatch for $wakeRelative" }
                        $wakeValidated = @(& $watchScript -Agent $Agent -RuntimeRoot $runtimeFull @watchOptions -ValidateOnly)
                        if ($wakeValidated.Count -ne 1) { throw 'Indexed wake validation sentinel mismatch' }
                        $wakeOne = $wakeValidated[0]
                        if ($wakeOne.schema -cne 'wd.watch-bridge-validate.v1' -or $wakeOne.status -cne 'validated' -or
                            $wakeOne.agent -cne $Agent -or $wakeOne.fleet_run_id -cne [string]$watchOptions.WakeFleetRunId -or
                            $wakeOne.log_generation -cne [string]$watchOptions.WakeLogGeneration) {
                            throw 'Indexed wake validation sentinel mismatch'
                        }
                    } finally { $wakeGate.Dispose() }
                } finally { $wakeManifestStream.Dispose() }
            }
            if ($requireWakeReady) {
                $wakeReadyCandidate = Join-Path $runtimeFull ("wake-watcher-ready-" + [guid]::NewGuid().ToString('N'))
                if (Test-Path -LiteralPath $wakeReadyCandidate) { throw 'Watcher readiness path already exists' }
                $wakeReadyPath = $wakeReadyCandidate
                $watchOptions.ReadyPath = $wakeReadyPath
            }
            $wakeStartup = [Diagnostics.Stopwatch]::StartNew()
            $wakeJob = Start-Job -Name $wakeJobName -ScriptBlock {
                param($scriptPath, $agentArg, $runtimeArg, [hashtable]$optionsArg)
                & $scriptPath -Agent $agentArg -RuntimeRoot $runtimeArg @optionsArg
            } -ArgumentList $watchScript, $Agent, $runtimeFull, $watchOptions
            if ($requireWakeReady) {
                while ($true) {
                    if ($wakeJob.State -notin @('NotStarted', 'Running')) {
                        Receive-Job -Job $wakeJob -Keep -ErrorAction Stop | Out-Null
                        throw "Watcher exited before reporting readiness ($($wakeJob.State))"
                    }
                    if ($wakeStartup.ElapsedMilliseconds -ge 10000) { throw 'Watcher readiness timed out' }
                    if ([IO.File]::Exists($wakeReadyPath) -and $wakeJob.State -eq 'Running') {
                        $wakeReady = $true
                        break
                    }
                    Start-Sleep -Milliseconds 50
                }
            }
            $wakeJobId = $wakeJob.Id
            $env:AGENT_BRIDGE_WAKE_JOB = [string]$wakeJobId
        } catch {
            if ($requireWakeReady) {
                if ($null -ne $wakeJob) { Remove-Job -Job $wakeJob -Force -ErrorAction SilentlyContinue }
                throw "Start-AgentBridgeSession: indexed wake watcher startup failed: $($_.Exception.Message)"
            }
            Write-Warning "Start-AgentBridgeSession: could not start wake watcher: $($_.Exception.Message)"
        } finally {
            if ($wakeReadyPath) { Remove-Item -LiteralPath $wakeReadyPath -ErrorAction SilentlyContinue }
        }
    } elseif ($requireWakeReady) {
        throw "Start-AgentBridgeSession: indexed wake watcher startup failed: watcher script is missing"
    }
}

# R23.1: launch an agent heartbeat job so active claims do not expire
# during long model turns or test runs. The job uses Send-Liveness.ps1
# every 60 s, which bumps last_heartbeat_utc for this agent's active
# claims. Operators can opt out via WAGGLE_BRIDGE_HEARTBEAT_ENABLED=0
# or -SkipHeartbeatJob.
# B7: mint this session's owner token before anything can claim. The
# raw token stays in this process's environment and is never written to
# disk; claims and heartbeats carry only its SHA-256, so another process
# cannot extend or steal this session's leases.
. (Join-Path $PSScriptRoot 'ClaimLeaseHeartbeat.ps1')
if (-not $env:AGENT_BRIDGE_OWNER_TOKEN) {
    $env:AGENT_BRIDGE_OWNER_TOKEN = New-BridgeOwnerToken
}
$sessionOwnerIdentity = Get-BridgeOwnerIdentity -SessionId $RunId
if ($null -ne $sessionOwnerIdentity) {
    # Seed the durable heartbeat immediately so a claim taken in the
    # first seconds of the session is already protected.
    [void](Write-BridgeSessionHeartbeat -Root $runtimeFull -AgentName $Agent `
        -Identity $sessionOwnerIdentity)
}

$heartbeatJobId = ''
$heartbeatEnabled = $env:WAGGLE_BRIDGE_HEARTBEAT_ENABLED -ne '0'
if ((-not $SkipHeartbeatJob) -and $heartbeatEnabled) {
    $heartbeatScript = Join-Path $PSScriptRoot 'Start-BridgeHeartbeat.ps1'
    if (Test-Path -LiteralPath $heartbeatScript) {
        try {
            $heartbeatJobName = "agent-bridge-heartbeat-$Agent"
            Stop-AgentBridgeExistingJob -Name $heartbeatJobName -EnvName 'AGENT_BRIDGE_HEARTBEAT_JOB'
            $job = Start-Job -Name $heartbeatJobName -ScriptBlock {
                param($scriptPath, $agentArg, $runtimeArg, $roleArg, $agentUuidArg, $capabilitiesArg, $sessionArg, $tokenArg)
                # B7: session id and owner token are passed explicitly.
                # The job must not depend on whichever environment
                # variables happen to be inherited, and without both it
                # cannot extend any lease.
                $env:AGENT_BRIDGE_OWNER_TOKEN = $tokenArg
                & $scriptPath `
                    -Agent $agentArg `
                    -RuntimeRoot $runtimeArg `
                    -Role $roleArg `
                    -AgentUuid $agentUuidArg `
                    -Capabilities $capabilitiesArg `
                    -SessionId $sessionArg
            } -ArgumentList $heartbeatScript, $Agent, $runtimeFull, $Role, $AgentUuid, (,@($Capabilities)), $RunId, ([string]$env:AGENT_BRIDGE_OWNER_TOKEN)
            $heartbeatJobId = $job.Id
            $env:AGENT_BRIDGE_HEARTBEAT_JOB = [string]$heartbeatJobId
        } catch {
            Write-Warning "Start-AgentBridgeSession: could not start heartbeat job: $($_.Exception.Message)"
        }
    }
}

# R23.1.1: register PowerShell.Exiting handler so the wake-watcher and
# heartbeat background jobs are stopped when the agent shell exits
# normally. Without this, the jobs orphan: a dead Codex/Claude session
# keeps emitting liveness/heartbeat events and bumping last_heartbeat_utc
# on its claims, defeating the stale-lease auto-release contract.
#
# The exit handler covers normal shutdown (`exit`, end-of-script, host
# close); it does NOT fire on Ctrl+C kill or process termination. For
# those cases, the operator runs Stop-AgentBridgeSession.ps1 manually
# (see runbook in BRIDGE_PROTOCOL.md). Idempotent via a session-scoped
# flag: dot-sourcing the same Start-AgentBridgeSession.ps1 twice in one
# shell registers only one cleanup handler.
$cleanupAlreadyRegistered = $null -ne `
    (Get-Variable -Name '__AgentBridgeCleanupRegistered' `
        -Scope Global -ErrorAction SilentlyContinue)
if (-not $cleanupAlreadyRegistered) {
    [void](Register-EngineEvent -SourceIdentifier 'PowerShell.Exiting' `
        -SupportEvent -Action {
        foreach ($envName in @('AGENT_BRIDGE_WAKE_JOB', 'AGENT_BRIDGE_HEARTBEAT_JOB')) {
            $jobId = [Environment]::GetEnvironmentVariable($envName, 'Process')
            if (-not $jobId) { continue }
            try {
                $job = Get-Job -Id $jobId -ErrorAction SilentlyContinue
                if ($job) {
                    Stop-Job -Job $job -ErrorAction SilentlyContinue
                    Remove-Job -Job $job -Force -ErrorAction SilentlyContinue
                }
            } catch {}
        }
    })
    Set-Variable -Name '__AgentBridgeCleanupRegistered' -Scope Global -Value $true
}

[pscustomobject]@{
    agent          = $Agent
    repo_root      = $repoFull
    primary_repo_root = $primaryRepoFull
    dedicated_worktree = $isDedicatedWorktree
    runtime_root   = $runtimeFull
    run_id         = $RunId
    session_id     = $RunId
    claim_owner_pid = $claimOwner.owner_pid
    claim_owner_process_start_utc = $claimOwner.owner_process_start_utc
    role           = $Role
    agent_uuid     = $AgentUuid
    capabilities   = @($Capabilities)
    git_branch     = $gitBranch
    wake_job_id    = $wakeJobId
    wake_enabled   = $wakeEnabled
    wake_ready     = $wakeReady
    heartbeat_job_id = $heartbeatJobId
    heartbeat_enabled = $heartbeatEnabled
    note           = 'Dot-source this script so env vars persist in the agent shell.'
}
