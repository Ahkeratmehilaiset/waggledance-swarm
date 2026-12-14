#requires -Version 5.1

function Get-WdSupervisedWatcherReservations {
    <#
    The caller supplies exactly three interactive plans (agent, agent_uuid, mode,
    session_id). A planned session_id is the fleet RunId passed to start-wd-agent.
    A retained session_id comes from the current launcher's attested RunId.
    For retained plans supply separate records (agent, agent_uuid, session_id, pid,
    process_start_utc) from the caller's verified launcher and handshake observation.
    process_start_utc is the live launcher StartTime in round-trip UTC format.
    This helper rechecks that exact PID/start lifetime with its own process read.
    The Tools record is a deterministic watcher reservation scoped to fleet and log.
    Pass the output directly to New-WdSupervisedWatcherContext -WatcherSessions.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string] $FleetRunId,
        [Parameter(Mandatory)][string] $LogGeneration,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]] $InteractivePlans,
        [AllowEmptyCollection()][object[]] $RetainedEvidence = @()
    )

    if ($FleetRunId -cnotmatch '\A[A-Za-z0-9._-]{1,128}\z' -or
        $LogGeneration -cnotmatch '\A[0-9a-f]{32}\z') {
        throw 'Watcher reservations require an exact fleet run and log generation'
    }
    # Provisioned interactive watcher inventory for this fleet.
    $agents = @('claude-rco-1', 'claude-rco-2', 'fable-5')
    if ($InteractivePlans.Count -ne $agents.Count) { throw 'Expected exactly three interactive watcher plans' }

    $field = {
        param($Object, [string]$Name)
        if ($null -eq $Object) { return }
        $property = $Object.PSObject.Properties[$Name]
        if ($null -ne $property) { $property.Value }
    }
    $uuids = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $processIds = [Collections.Generic.HashSet[int]]::new()
    $retainedCount = 0

    $interactive = @(foreach ($agent in $agents) {
        $plans = @($InteractivePlans | Where-Object { (& $field $_ 'agent') -ceq $agent })
        if ($plans.Count -ne 1) { throw "Missing or ambiguous watcher plan: $agent" }
        $plan = $plans[0]
        $uuid = & $field $plan 'agent_uuid'
        $mode = & $field $plan 'mode'
        $session = & $field $plan 'session_id'
        if ($uuid -isnot [string] -or $uuid -notmatch '\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z' -or
            -not $uuids.Add($uuid) -or $session -isnot [string] -or $session -cnotmatch '\A[A-Za-z0-9._-]{1,128}\z') {
            throw "Invalid or shared watcher identity: $agent"
        }
        $observations = @($RetainedEvidence | Where-Object { (& $field $_ 'agent') -ceq $agent })
        if ($mode -ceq 'planned') {
            if ($session -cne $FleetRunId -or $observations.Count -ne 0) {
                throw "Planned watcher has a cross-run or retained identity: $agent"
            }
        } elseif ($mode -ceq 'retained') {
            if ($observations.Count -ne 1) { throw "Missing or ambiguous retained launcher evidence: $agent" }
            $retainedCount++
            $observation = $observations[0]
            $watcherPid = & $field $observation 'pid'
            $startedText = & $field $observation 'process_start_utc'
            $started = [DateTimeOffset]::MinValue
            if ((& $field $observation 'agent_uuid') -ine $uuid -or (& $field $observation 'session_id') -cne $session -or
                ($watcherPid -isnot [int] -and $watcherPid -isnot [long]) -or $watcherPid -lt 1 -or
                $watcherPid -gt [int]::MaxValue -or -not $processIds.Add([int]$watcherPid) -or
                $startedText -isnot [string] -or -not [DateTimeOffset]::TryParseExact(
                    $startedText, 'o', [Globalization.CultureInfo]::InvariantCulture,
                    [Globalization.DateTimeStyles]::None, [ref]$started) -or $started.Offset -ne [TimeSpan]::Zero) {
                throw "Retained launcher evidence does not bind this watcher identity: $agent"
            }

            $process = Get-Process -Id $watcherPid -ErrorAction SilentlyContinue
            if ($null -eq $process) { throw "Retained launcher is unavailable: $agent" }
            try {
                if ($process.HasExited -or $process.ProcessName -notin @('powershell','pwsh') -or
                    $process.StartTime.ToUniversalTime().Ticks -ne $started.UtcTicks) {
                    throw "Retained launcher lifetime differs from attestation: $agent"
                }
            } finally { $process.Dispose() }
        } else {
            throw "Unknown watcher plan mode: $agent"
        }

        [pscustomobject]@{
            agent = $agent
            fleet_run_id = $FleetRunId
            log_generation = $LogGeneration
            session_generation = $session
        }
    })
    if ($RetainedEvidence.Count -ne $retainedCount) { throw 'Unexpected retained evidence outside the watcher plan' }

    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $material = [Text.Encoding]::UTF8.GetBytes("wd-watcher-codex-tools-1.v1/$FleetRunId/$LogGeneration")
        $reservation = [BitConverter]::ToString($sha.ComputeHash($material)).Replace('-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
    $tools = [pscustomobject]@{
        agent = 'codex-tools-1'
        fleet_run_id = $FleetRunId
        log_generation = $LogGeneration
        session_generation = "wd-watcher-codex-tools-1-$reservation"
    }
    return @($tools) + $interactive
}
