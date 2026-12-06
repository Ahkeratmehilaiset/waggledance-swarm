#requires -Version 5.1
<#
.SYNOPSIS
  Fail-closed, one-command reboot restore for the WaggleDance agent fleet.

.DESCRIPTION
  Preflights the entire pinned fleet before the first mutation. An Apply run
  runs codex update, claude update and grok update once without version pins
  (a Grok-only update failure is recorded and does not stop the lanes),
  resolves the current Grok model, ensures
  the supervisor-managed Tools consumer, and launches missing interactive lanes.
  DryRun performs validation and prints the update/launch plan without updating,
  writing handshake files, or starting fleet processes. With neither mode
  switch, the launcher defaults to DryRun; mutation always requires -Apply.
  Supervisor OFF is the standing operator state: restore never registers,
  enables, starts or one-shot bootstraps WD-Supervisor, and it refuses unless
  that task is exactly Disabled. The four bridge watchers and Tools start
  afterwards from the non-elevated -Auto fleet wrapper (WdBridgeLimitedBootstrap.ps1).
  -SupervisorOff is still accepted and changes nothing.
#>
[CmdletBinding()]
param(
  [string] $ManifestPath = '',
  [string] $RunId = '',
  [string] $ExternalSessionsPath = '',
  [string] $ExternalSessionsHash = '',
  [ValidateRange(10, 300)]
  [int] $HandshakeTimeoutSeconds = 90,
  [switch] $SkipCliUpdate,
  [switch] $NoBridgeConversation,
  [switch] $SupervisorOff,
  [switch] $Apply,
  [switch] $DryRun
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$script:WdGitExecutable = ''
$fleetBootStartedUtc = [datetime]::UtcNow
# The paired elevated child sets a run-specific PowerShell variable after its
# dry run. Consume it before starting any lanes. Child processes never inherit it.
$wdPairedRun = Get-Variable -Name WdLimitedPublisherRunId -Scope Global -ErrorAction SilentlyContinue
$wdLimitedOwnsPublisher = $Apply -and $RunId -and $null -ne $wdPairedRun -and $wdPairedRun.Value -ceq $RunId
$wdRestoreChannel = $null
if ($wdLimitedOwnsPublisher) {
  Remove-Variable -Name WdLimitedPublisherRunId -Scope Global
  $pairedChannel = Get-Variable -Name WdLimitedRestoreChannel -Scope Global -ErrorAction SilentlyContinue
  if ($pairedChannel) {
    $wdRestoreChannel = $pairedChannel.Value
    Remove-Variable -Name WdLimitedRestoreChannel -Scope Global
    if ($wdRestoreChannel.RunId -cne $RunId) { throw 'Restore channel belongs to another run' }
  }
}

function Join-WdTerminalArguments {
  param([Parameter(Mandatory)] [string[]] $Arguments)

  $quoted = foreach ($argument in $Arguments) {
    # Terminal handles its own command delimiters after Windows splits argv.
    $value = $argument.Replace(';', '\;')
    if ($value.Length -gt 0 -and $value -notmatch '[\s"]') { $value; continue }

    # Preserve backslashes before a literal quote or the closing delimiter.
    $escaped = [regex]::Replace($value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    '"' + $escaped + '"'
  }
  return ($quoted -join ' ')
}

function Start-WdBridgeConversationWindow {
  param(
    [Parameter(Mandatory)] [string] $HostExecutable,
    [Parameter(Mandatory)] [string] $ViewerPath,
    [Parameter(Mandatory)] [string] $ReaderPath,
    [Parameter(Mandatory)] [string] $RuntimeRoot,
    [string] $WakeFleetPath
  )
  foreach ($path in @($HostExecutable, $ViewerPath, $ReaderPath)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
      throw "conversation window input is missing: $path"
    }
  }
  $runtime = [IO.Path]::GetFullPath($RuntimeRoot).TrimEnd('\')
  if (-not (Test-Path -LiteralPath $runtime -PathType Container)) {
    throw 'conversation window runtime directory is missing'
  }
  # File invocation only: message text is never interpolated into executable code.
  $arguments = @(
    '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
    ('"{0}"' -f [IO.Path]::GetFullPath($ViewerPath)),
    '-RuntimeRoot', ('"{0}"' -f $runtime),
    '-ReaderPath', ('"{0}"' -f [IO.Path]::GetFullPath($ReaderPath))
  )
  if ($WakeFleetPath) {
    $arguments += '-WakeFleetPath', ('"{0}"' -f [IO.Path]::GetFullPath($WakeFleetPath))
  }
  Start-Process -FilePath $HostExecutable -ArgumentList ($arguments -join ' ') `
    -WindowStyle Normal -PassThru
}

function Initialize-WdFleetWakeGeneration {
  param(
    [Parameter(Mandatory)] [string] $BundleRoot,
    [Parameter(Mandatory)] $FilePins,
    [Parameter(Mandatory)] [string] $ExpectedManifestHash,
    [Parameter(Mandatory)] [datetime] $BootStartedUtc,
    [Parameter(Mandatory)] [string] $HandshakeDirectory,
    [Parameter(Mandatory)] [string] $LogDirectory,
    [object[]] $SupervisedLaneStates,
    [hashtable] $AttestationPaths,
    [hashtable] $RestoreChannel
  )

  # The waiter library imports the guard next to it. Keep both verified files
  # open without write or delete sharing until the publication is complete.
  $streams = [Collections.Generic.List[IO.FileStream]]::new()
  $sha = [Security.Cryptography.SHA256]::Create()
  try {
    $libraries = @('tools-bootstrap/tools/wd_wake_guard.ps1',
      'tools-bootstrap/tools/wd_wake_waiter_lease.ps1', 'WdWorkerLanes.ps1')
    $prepareWatchers = $PSBoundParameters.ContainsKey('SupervisedLaneStates')
    if ($prepareWatchers) {
      $libraries += 'WdSupervisedWatcherReservations.ps1', 'WdBridgeLimitedBootstrap.ps1'
    }
    if ($RestoreChannel) {
      if (!$prepareWatchers -or $RestoreChannel.RunId -cne [IO.Path]::GetFileName($HandshakeDirectory)) {
        throw 'Restore channel requires the matching paired fleet run'
      }
      $monitorRelative = 'tools-bootstrap/.agent-bridge/bin/Monitor-AgentBridge.ps1'
      $libraries += 'WdWakeRestoreChannel.ps1', 'tools-bootstrap/.agent-bridge/bin/BridgeLogReader.ps1',
        'tools-bootstrap/.agent-bridge/bin/BridgeIncrementalReader.ps1', $monitorRelative
    }
    foreach ($relative in $libraries) {
      $pin = $FilePins.PSObject.Properties[$relative]
      if ($null -eq $pin -or [string]$pin.Value -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw "Missing deployment hash for $relative"
      }
      $path = Join-Path $BundleRoot $relative
      [void](Assert-WdFleetPathWithoutReparse -Path $path -TrustedRoot $BundleRoot -ExpectedType Leaf)
      $stream = [IO.File]::Open($path, 'Open', 'Read', 'Read')
      $streams.Add($stream)
      $digest = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '')
      if ($digest -ine $pin.Value) { throw "Deployment hash mismatch for $relative" }
    }
    . (Join-Path $BundleRoot 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1')
    . (Join-Path $BundleRoot 'WdWorkerLanes.ps1')
    $bundle = Get-WdWorkerLaneBundle -BundleRoot $BundleRoot -ExpectedManifestHash $ExpectedManifestHash
    # Tools starts separately, but its waiter consumes the same fleet record.
    $lanes = @($bundle.fleet.lanes) + @($bundle.fleet.tools_supervisor)
    if ($bundle.enabled) { $lanes += @($bundle.lanes) }
    if (@($lanes.agent | Sort-Object -Unique).Count -ne $lanes.Count) {
      throw 'Duplicate lane in the wake fleet record'
    }
    $fleetRecord = [ordered]@{
      schema = 'wd.wake-fleet.v1'
      index_publication = 'wd.wake-index-state.v1'
      fleet_run_id = [IO.Path]::GetFileName($HandshakeDirectory)
      boot_started_utc = $BootStartedUtc.ToUniversalTime().ToString('o')
      lanes = @(foreach ($lane in $lanes) {
        [ordered]@{ agent = $lane.agent; folder = [IO.Path]::Combine($lane.worktree, '.codex-audit') }
      })
    }
    if ($RestoreChannel) {
      . (Join-Path $BundleRoot 'tools-bootstrap/.agent-bridge/bin/BridgeIncrementalReader.ps1')
      $logPath = Join-Path $LogDirectory 'events.jsonl'
      $baseline = Read-BridgeEventTail -Path $logPath -MaxLines 1
      $startupCursor = $baseline.candidate_cursor
      if ($baseline.status -ceq 'IDLE' -and $baseline.reason -ceq 'no_rows' -and !$startupCursor) {
        # The first row is still being written. Preserve offset zero even if a
        # newline arrives between the tail read and identification of the file.
        $first = Read-BridgeEventDelta -Path $logPath -Cursor $null -MaxRows 1
        if ($first.status -in 'IDLE','OK' -and $first.candidate_cursor) {
          $startupCursor = New-BridgeLogCandidateCursor -Offset 0 -FileIdentity $first.candidate_cursor.file_identity `
            -Generation $first.candidate_cursor.generation
        }
      }
      if ($baseline.status -notin 'OK','IDLE' -or !$startupCursor) {
        throw "Cannot establish a complete, identity-bound fleet startup cursor: $($baseline.reason)"
      }
      $fleetRecord.startup_cursor = $startupCursor
    }
    $generation = [guid]::NewGuid().ToString('N')
    if ($prepareWatchers) {
      . (Join-Path $BundleRoot 'WdSupervisedWatcherReservations.ps1')
      . (Join-Path $BundleRoot 'WdBridgeLimitedBootstrap.ps1')
      $retained = @()
      $plans = @(foreach ($state in $SupervisedLaneStates) {
        $lane = $state.lane
        if ($lane.agent -cnotin @('claude-rco-1', 'claude-rco-2', 'fable-5')) { continue }
        $session = $fleetRecord.fleet_run_id
        $mode = 'planned'
        if ($state.live.Count -gt 0) {
          $observed = $state.live[0]
          if ($state.live.Count -ne 1 -or -not (Test-LaneGenerationAttestation -Lane $lane -Process $observed @AttestationPaths)) {
            throw "Cannot reserve retained watcher for $($lane.agent) without a unique attested launcher"
          }
          $process = Get-Process -Id $observed.ProcessId -ErrorAction Stop
          try {
            $started = $process.StartTime.ToUniversalTime()
            # CIM creation times omit the last (100 ns) digit.
            $ticks = $started.Ticks - $observed.CreationDate.ToUniversalTime().Ticks
            if ($ticks -lt 0 -or $ticks -gt 9) { throw "Retained launcher PID changed for $($lane.agent)" }
          } finally { $process.Dispose() }
          $mode = 'retained'
          $session = Get-NamedCommandLineArgumentValue -CommandLine $observed.CommandLine -Name 'RunId'
          $retained += [pscustomobject]@{agent=$lane.agent; agent_uuid=$lane.agent_uuid; session_id=$session
            pid=[int]$observed.ProcessId; process_start_utc=([datetimeoffset]$started).ToString('o')}
        }
        [pscustomobject]@{agent=$lane.agent; agent_uuid=$lane.agent_uuid; mode=$mode; session_id=$session}
      })
      $reservations = @(Get-WdSupervisedWatcherReservations -FleetRunId $fleetRecord.fleet_run_id `
        -LogGeneration $generation -InteractivePlans $plans -RetainedEvidence $retained)
      if ($RestoreChannel) {
        $nativeMonitorAgents = @()
        $monitor = Get-Command -Name (Join-Path $BundleRoot $monitorRelative) -CommandType ExternalScript -ErrorAction Stop
        $wakeParameters = 'WakeFleetDirectory','WakeLaneDirectory','WakeFleetRunId',
          'WakeLogGeneration','WakeSessionGeneration','WakeFleetRecordSha256'
        if (@($wakeParameters | Where-Object { !$monitor.Parameters.ContainsKey($_) }).Count -eq 0) {
          foreach ($plan in $plans) {
            if ($plan.mode -cne 'planned') { continue }
            $registered = @($fleetRecord.lanes | Where-Object { $_.agent -ceq $plan.agent })
            if ($registered.Count -ne 1) { throw "Missing native Monitor registration for $($plan.agent)" }
            $registered[0]['wake_owner'] = 'native_monitor'
            $nativeMonitorAgents += $plan.agent
          }
        } else {
          Write-Warning 'Packaged Monitor lacks pinned cursor support. Claude lanes retain supervised watchers.'
        }
      }
    }
    [void](Assert-WdFleetPathWithoutReparse -Path $HandshakeDirectory `
      -TrustedRoot ([IO.Path]::GetPathRoot($HandshakeDirectory)) -ExpectedType Directory -AllowMissing)
    $bytes = [Text.Encoding]::UTF8.GetBytes(($fleetRecord | ConvertTo-Json -Compress -Depth 4))
    if ($RestoreChannel) {
      # Paired restore: the Limited parent owns every write in the run directory.
      # This elevated child builds the same records and sends them over the
      # checked channel; the parent writes them before it starts the publisher.
      if ([IO.Path]::GetFullPath($HandshakeDirectory).TrimEnd([char]92) -ieq [IO.Path]::GetFullPath($LogDirectory).TrimEnd([char]92)) {
        throw 'Wake generation requires a separate directory'
      }
      $generationBytes = [Text.Encoding]::ASCII.GetBytes(('{"generation":"' + $generation + '"}'))
      $fleetHash = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '')
      $context = New-WdSupervisedWatcherContext -EnableIndexedWake -FleetDirectory $HandshakeDirectory `
        -FleetRunId $fleetRecord.fleet_run_id -FleetRecordSha256 $fleetHash -LogGeneration $generation `
        -WatcherSessions $reservations -FleetRecordBytes $bytes -LogGenerationRecordBytes $generationBytes
      . (Join-Path $BundleRoot 'WdWakeRestoreChannel.ps1')
      Send-WdWakeRestoreContext -Name $RestoreChannel.Name -ParentProcessId $RestoreChannel.ParentProcessId `
        -ContextSha256 $context.WakeWatcherContextSha256 -LogGenerationRecord $generationBytes -FleetRecord $bytes `
        -WatcherContext $context.WakeWatcherContextBytes -TimeoutMilliseconds $RestoreChannel.TimeoutMilliseconds `
        -ReadyFrameTimeoutMilliseconds $RestoreChannel.ReadyFrameTimeoutMilliseconds
      # The parent acknowledged readiness. Read only: the records it wrote must be the ones sent.
      foreach ($record in @(
          @{Name='wake-log-generation.json'; Bytes=$generationBytes}, @{Name='wake-fleet.json'; Bytes=$bytes},
          @{Name='wake-supervised-watchers.json'; Bytes=$context.WakeWatcherContextBytes})) {
        $path = Join-Path $HandshakeDirectory $record.Name
        if ([IO.File]::GetAttributes($path) -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
          throw "Paired parent did not write an ordinary $($record.Name)"
        }
        $stream = [IO.File]::Open($path, 'Open', 'Read', 'Read')
        try {
          $expected = [BitConverter]::ToString($sha.ComputeHash($record.Bytes))
          if ($stream.Length -ne $record.Bytes.Length -or [BitConverter]::ToString($sha.ComputeHash($stream)) -cne $expected) {
            throw "Paired parent wrote a different $($record.Name)"
          }
        } finally { $stream.Dispose() }
      }
      return @{FleetRecordSha256=$fleetHash; LogGeneration=$generation; NativeMonitorAgents=$nativeMonitorAgents}
    }
    [void](New-Item -ItemType Directory -Path $HandshakeDirectory -ErrorAction Stop)
    [void](Initialize-WdWakeLogGeneration -Directory $HandshakeDirectory `
      -LogDirectory $LogDirectory -Generation $generation)
    $temp = Join-Path $HandshakeDirectory ([IO.Path]::GetRandomFileName())
    try {
      [IO.File]::WriteAllBytes($temp, $bytes)
      [IO.File]::Move($temp, (Join-Path $HandshakeDirectory 'wake-fleet.json'))
    } finally { [IO.File]::Delete($temp) }
    if ($prepareWatchers) {
      $fleetHash = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '')
      $context = New-WdSupervisedWatcherContext -EnableIndexedWake -FleetDirectory $HandshakeDirectory `
        -FleetRunId $fleetRecord.fleet_run_id -FleetRecordSha256 $fleetHash -LogGeneration $generation `
        -WatcherSessions $reservations
    }
  } finally {
    foreach ($stream in $streams) { $stream.Dispose() }
    $sha.Dispose()
  }
}

function Set-WdFleetWindowsPowerShellModulePath {
  if ($PSVersionTable.PSEdition -cne 'Desktop') { return }
  $roots = [Collections.Generic.List[string]]::new()
  $documents = [Environment]::GetFolderPath('MyDocuments')
  if (-not [string]::IsNullOrWhiteSpace($documents)) {
    [void]$roots.Add([IO.Path]::Combine($documents, 'WindowsPowerShell', 'Modules'))
  }
  $programFiles = [string]$env:ProgramFiles
  if (-not [string]::IsNullOrWhiteSpace($programFiles)) {
    [void]$roots.Add([IO.Path]::Combine($programFiles, 'WindowsPowerShell', 'Modules'))
  }
  [void]$roots.Add([IO.Path]::Combine($PSHOME, 'Modules'))
  $env:PSModulePath = @($roots) -join [IO.Path]::PathSeparator
}
Set-WdFleetWindowsPowerShellModulePath

function Resolve-WdLauncherMode {
  param(
    [bool] $ApplyRequested,
    [bool] $DryRunRequested
  )

  if ($ApplyRequested -and $DryRunRequested) {
    throw 'Apply and DryRun are mutually exclusive'
  }
  if ($ApplyRequested) { return 'Apply' }
  return 'DryRun'
}

function Assert-WdLauncherBundleMode {
  param(
    [Parameter(Mandatory)] [string] $BundleMode,
    [Parameter(Mandatory)] [string] $LauncherMode
  )

  if ($BundleMode -notin @('source', 'deployed')) {
    throw "unsupported reboot bundle mode: $BundleMode"
  }
  if ($LauncherMode -notin @('Apply', 'DryRun')) {
    throw "unsupported reboot launcher mode: $LauncherMode"
  }
  if ($BundleMode -ceq 'source' -and $LauncherMode -cne 'DryRun') {
    throw 'source-tree reboot rehearsal requires -DryRun'
  }
}

function Get-WdSupervisorInvocationPlan {
  param(
    [Parameter(Mandatory)] [string] $BundleMode,
    [Parameter(Mandatory)] [string] $SourceScript,
    [Parameter(Mandatory)] [string] $SourceConfig,
    [Parameter(Mandatory)] [string] $DeployedScript
  )

  if ($BundleMode -ceq 'source') {
    return [pscustomobject]@{
      preflight_script = $SourceScript
      preflight_parameters = @{ ConfigPath = $SourceConfig }
      apply_script = ''
      apply_parameters = @{}
      verify_script = ''
      verify_parameters = @{}
    }
  }
  if ($BundleMode -cne 'deployed') {
    throw "unsupported reboot bundle mode: $BundleMode"
  }
  return [pscustomobject]@{
    preflight_script = $DeployedScript
    preflight_parameters = @{}
    apply_script = $DeployedScript
    apply_parameters = @{ Apply = $true }
    verify_script = $DeployedScript
    verify_parameters = @{}
  }
}

$modeWasDefaulted = -not $Apply -and -not $DryRun
$launcherMode = Resolve-WdLauncherMode `
  -ApplyRequested ([bool]$Apply) `
  -DryRunRequested ([bool]$DryRun)
$Apply = $launcherMode -ceq 'Apply'
$DryRun = $launcherMode -ceq 'DryRun'
if ($modeWasDefaulted) {
  Write-Warning 'No mode switch supplied; defaulting to byte-inert DryRun. Use -Apply to mutate.'
}
# Supervisor OFF is the standing operator state (2026-09-30): no switch and no record is
# needed, and this release has no ON path. Restore therefore never registers, enables,
# starts or one-shot bootstraps WD-Supervisor and refuses unless it is exactly Disabled.
# Elevated workers would be opaque to a later Limited supervisor, so the four bridge
# watchers and Tools start afterwards from the non-elevated -Auto fleet wrapper
# (WdBridgeLimitedBootstrap.ps1) under the same Global reconcile mutexes.
$restoreSupervisorOff = $true
$bundleManifestAnchor = ''
if (-not $ManifestPath) {
  $ManifestPath = Join-Path $PSScriptRoot 'wd-fleet.json'
}

function Resolve-NormalizedPath {
  param([Parameter(Mandatory)] [string] $Path)
  return [System.IO.Path]::GetFullPath($Path).TrimEnd('\')
}

function Enter-WdFleetRebootMutex {
  param([Parameter(Mandatory)] [Threading.Mutex] $Mutex)

  try {
    return [bool]$Mutex.WaitOne(0)
  }
  catch [Threading.AbandonedMutexException] {
    # The terminating owner relinquished the mutex. The caller now owns it and
    # must release it in the normal finally path. This is expected after an
    # abrupt shutdown and must not prevent the fail-closed recovery preflight.
    return $true
  }
}

function Read-Utf8FleetSnapshot {
  param([Parameter(Mandatory)] [string] $Path)

  $bytes = [IO.File]::ReadAllBytes($Path)
  $sha = [Security.Cryptography.SHA256]::Create()
  try {
    $hash = [BitConverter]::ToString(
      $sha.ComputeHash($bytes)
    ).Replace('-', '')
  } finally {
    $sha.Dispose()
  }
  $text = [Text.Encoding]::UTF8.GetString($bytes)
  if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) {
    $text = $text.Substring(1)
  }
  return [pscustomobject]@{ Hash = $hash; Text = $text }
}

function Assert-WdFleetPathWithoutReparse {
  param(
    [Parameter(Mandatory)] [string] $Path,
    [Parameter(Mandatory)] [string] $TrustedRoot,
    [ValidateSet('Directory', 'Leaf', 'Any')] [string] $ExpectedType,
    [switch] $AllowMissing
  )

  $separator = [IO.Path]::DirectorySeparatorChar
  $candidate = [IO.Path]::GetFullPath($Path).TrimEnd($separator)
  $rootCandidate = [IO.Path]::GetFullPath($TrustedRoot)
  $root = if ($rootCandidate.Equals(
      [IO.Path]::GetPathRoot($rootCandidate),
      [StringComparison]::OrdinalIgnoreCase
    )) { $rootCandidate } else { $rootCandidate.TrimEnd($separator) }
  if (
    -not $candidate.Equals($root, [StringComparison]::OrdinalIgnoreCase) -and
    -not $candidate.StartsWith(
      $root.TrimEnd($separator) + $separator,
      [StringComparison]::OrdinalIgnoreCase
    )
  ) {
    throw "fleet safety path escaped its trusted root: $candidate"
  }
  if (-not (Test-Path -LiteralPath $root -PathType Container)) {
    throw "fleet safety path root is missing: $root"
  }
  $rootItem = Get-Item -LiteralPath $root -Force -ErrorAction Stop
  if (($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
    throw "fleet safety path root is a reparse point: $root"
  }
  $relative = $candidate.Substring($root.Length).TrimStart($separator)
  $current = $root
  $missing = $false
  $currentItem = $rootItem
  foreach ($segment in @($relative.Split($separator))) {
    if (-not $segment) { continue }
    if (
      ($currentItem.Attributes -band [IO.FileAttributes]::Directory) -eq 0
    ) {
      throw "fleet safety path ancestor is not a directory: $current"
    }
    $next = Join-Path $current $segment
    $nextItem = if (Test-Path -LiteralPath $next) {
      Get-Item -LiteralPath $next -Force -ErrorAction Stop
    } else {
      $null
    }
    if ($null -eq $nextItem) {
      # Test-Path and Get-Item can both report a dangling reparse point as
      # missing.  Enumerate the already-validated parent only on that path so
      # the link object itself is still inspected.  Existing protected paths
      # such as WindowsApps remain usable without directory-list permission.
      $matches = @(
        Get-ChildItem -LiteralPath $current -Force -ErrorAction Stop |
          Where-Object {
            ([string]$_.Name).Equals(
              $segment,
              [StringComparison]::OrdinalIgnoreCase
            )
          }
      )
      if ($matches.Count -eq 0) {
        $missing = $true
        $current = $next
        break
      }
      if ($matches.Count -ne 1) {
        throw "fleet safety path component is ambiguous: $next"
      }
      if (($matches[0].Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "fleet safety path component is a reparse point: $next"
      }
      throw "fleet safety path component could not be inspected: $next"
    }
    $currentItem = $nextItem
    $current = [IO.Path]::GetFullPath([string]$currentItem.FullName)
    if (($currentItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
      throw "fleet safety path component is a reparse point: $current"
    }
  }
  if ($missing) {
    if ($AllowMissing) { return $candidate }
    throw "fleet safety path component is missing: $current"
  }
  if ($ExpectedType -ceq 'Directory' -and
      ($currentItem.Attributes -band [IO.FileAttributes]::Directory) -eq 0) {
    throw "fleet safety path is not a directory: $candidate"
  }
  if ($ExpectedType -ceq 'Leaf' -and
      ($currentItem.Attributes -band [IO.FileAttributes]::Directory) -ne 0) {
    throw "fleet safety path is not a file: $candidate"
  }
  return $candidate
}

function Initialize-WdFleetFileIdentityNative {
  if ('WaggleDance.FleetFileIdentityNative' -as [type]) { return }
  Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

namespace WaggleDance {
  [StructLayout(LayoutKind.Sequential)]
  public struct FleetByHandleFileInformation {
    public uint FileAttributes;
    public System.Runtime.InteropServices.ComTypes.FILETIME CreationTime;
    public System.Runtime.InteropServices.ComTypes.FILETIME LastAccessTime;
    public System.Runtime.InteropServices.ComTypes.FILETIME LastWriteTime;
    public uint VolumeSerialNumber;
    public uint FileSizeHigh;
    public uint FileSizeLow;
    public uint NumberOfLinks;
    public uint FileIndexHigh;
    public uint FileIndexLow;
  }

  public static class FleetFileIdentityNative {
    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    public static extern bool GetFileInformationByHandle(
      IntPtr fileHandle,
      out FleetByHandleFileInformation fileInformation
    );
  }
}
'@
}

function Get-WdFleetOpenFileIdentity {
  param([Parameter(Mandatory)] [IO.FileStream] $Stream)

  Initialize-WdFleetFileIdentityNative
  $information = New-Object WaggleDance.FleetByHandleFileInformation
  if (-not [WaggleDance.FleetFileIdentityNative]::GetFileInformationByHandle(
      $Stream.SafeFileHandle.DangerousGetHandle(),
      [ref]$information
    )) {
    $nativeCode = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
    $nativeError = New-Object ComponentModel.Win32Exception($nativeCode)
    throw "GetFileInformationByHandle failed: $nativeCode ($($nativeError.Message))"
  }
  return ('windows-file-id-v1:{0:x8}:{1:x8}:{2:x8}' -f
      ([uint32]$information.VolumeSerialNumber),
      ([uint32]$information.FileIndexHigh),
      ([uint32]$information.FileIndexLow))
}

function Get-WdFleetOpenPrefixHash {
  param(
    [Parameter(Mandatory)] [IO.FileStream] $Stream,
    [Parameter(Mandatory)] [int64] $Length
  )

  if ($Length -lt 0 -or $Stream.Length -lt $Length) {
    throw 'canonical bridge prefix length is invalid'
  }
  $Stream.Position = 0
  $sha = [Security.Cryptography.SHA256]::Create()
  try {
    $buffer = New-Object byte[] 1048576
    [int64]$remaining = $Length
    while ($remaining -gt 0) {
      $requested = [int][Math]::Min([int64]$buffer.Length, $remaining)
      $read = [int]$Stream.Read($buffer, 0, $requested)
      if ($read -le 0) {
        throw 'canonical bridge prefix ended before its frozen length'
      }
      [void]$sha.TransformBlock($buffer, 0, $read, $buffer, 0)
      $remaining -= $read
    }
    $empty = New-Object byte[] 0
    [void]$sha.TransformFinalBlock($empty, 0, 0)
    return ([BitConverter]::ToString($sha.Hash)).Replace('-', '')
  } finally {
    $sha.Dispose()
  }
}

function Get-WdBridgePrefixSnapshot {
  param([Parameter(Mandatory)] [string] $Path)

  $stream = New-Object IO.FileStream(
    $Path,
    [IO.FileMode]::Open,
    [IO.FileAccess]::Read,
    [IO.FileShare]::ReadWrite
  )
  try {
    [int64]$length = $stream.Length
    return [pscustomobject]@{
      path = [IO.Path]::GetFullPath($Path)
      file_identity = Get-WdFleetOpenFileIdentity -Stream $stream
      prefix_length = $length
      prefix_sha256 = Get-WdFleetOpenPrefixHash -Stream $stream -Length $length
    }
  } finally {
    $stream.Dispose()
  }
}

function Assert-WdBridgePrefixPreserved {
  param([Parameter(Mandatory)] $Baseline)

  $stream = New-Object IO.FileStream(
    ([string]$Baseline.path),
    [IO.FileMode]::Open,
    [IO.FileAccess]::Read,
    [IO.FileShare]::ReadWrite
  )
  try {
    $identity = Get-WdFleetOpenFileIdentity -Stream $stream
    if ([string]$identity -cne [string]$Baseline.file_identity) {
      throw 'canonical bridge file identity changed during fleet restore'
    }
    if ($stream.Length -lt [int64]$Baseline.prefix_length) {
      throw 'canonical bridge was truncated during fleet restore'
    }
    $hash = Get-WdFleetOpenPrefixHash `
      -Stream $stream `
      -Length ([int64]$Baseline.prefix_length)
    if ([string]$hash -cne [string]$Baseline.prefix_sha256) {
      throw 'canonical bridge prefix changed during fleet restore'
    }
  } finally {
    $stream.Dispose()
  }
}

function Get-WdSpoolInventory {
  param([Parameter(Mandatory)] [string] $Path)

  $root = [IO.Path]::GetFullPath($Path).TrimEnd('\')
  $rootItem = Get-Item -LiteralPath $root -Force -ErrorAction Stop
  if (($rootItem.Attributes -band [IO.FileAttributes]::Directory) -eq 0) {
    throw "bridge spool is not a directory: $root"
  }
  if (($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
    throw "bridge spool is a reparse point: $root"
  }

  # A production spool contains durable lifecycle directories such as
  # archive, delivered, quarantine, replayed, and superseded. Walk each
  # directory only after proving that the directory object is not a reparse
  # point; Get-ChildItem -Recurse would cross a link before we could reject it.
  $pendingDirectories = New-Object 'System.Collections.Generic.Queue[string]'
  $pendingDirectories.Enqueue($root)
  $rows = New-Object 'System.Collections.Generic.List[object]'
  while ($pendingDirectories.Count -gt 0) {
    $directory = $pendingDirectories.Dequeue()
    $directoryItem = Get-Item -LiteralPath $directory -Force -ErrorAction Stop
    if (
      ($directoryItem.Attributes -band [IO.FileAttributes]::Directory) -eq 0 -or
      ($directoryItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0
    ) {
      throw "bridge spool directory changed before inventory: $directory"
    }
    $items = @(
      Get-ChildItem -LiteralPath $directory -Force -ErrorAction Stop |
        Sort-Object -Property Name
    )
    foreach ($item in $items) {
      $fullName = [IO.Path]::GetFullPath([string]$item.FullName)
      if (-not $fullName.StartsWith(
          ($root + '\'),
          [StringComparison]::OrdinalIgnoreCase
        )) {
        throw "bridge spool item escaped its root: $fullName"
      }
      $relativePath = $fullName.Substring($root.Length + 1)
      if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "bridge spool contains a reparse point: $fullName"
      }
      # A .pending entry directly under spool is an active/uncommitted WAL and
      # must block restore. Lifecycle directories may legitimately preserve
      # quarantined .pending artifacts as immutable evidence; inventory and
      # hash those like every other nested file.
      if ($directory.Equals($root, [StringComparison]::OrdinalIgnoreCase) -and
          ([string]$item.Name).EndsWith(
          '.pending',
          [StringComparison]::OrdinalIgnoreCase
        )) {
        throw "bridge spool contains a pending WAL: $fullName"
      }
      if ($item.PSIsContainer) {
        [void]$rows.Add([pscustomobject]@{
          path = $relativePath
          kind = 'directory'
          length = [int64]0
          sha256 = ''
        })
        $pendingDirectories.Enqueue($fullName)
        continue
      }
      $before = Get-Item -LiteralPath $fullName -Force -ErrorAction Stop
      $hash = (Get-FileHash -LiteralPath $fullName -Algorithm SHA256).Hash
      $after = Get-Item -LiteralPath $fullName -Force -ErrorAction Stop
      if (
        [int64]$before.Length -ne [int64]$after.Length -or
        $before.LastWriteTimeUtc -ne $after.LastWriteTimeUtc
      ) {
        throw "bridge spool file changed while inventorying: $fullName"
      }
      [void]$rows.Add([pscustomobject]@{
        path = $relativePath
        kind = 'file'
        length = [int64]$after.Length
        sha256 = [string]$hash
      })
    }
  }
  return @($rows.ToArray() | Sort-Object -Property path)
}

function Assert-WdSpoolInventoryExact {
  param(
    [Parameter(Mandatory)] [string] $Path,
    [Parameter(Mandatory)] [AllowEmptyCollection()] [object[]] $Baseline
  )

  $current = @(Get-WdSpoolInventory -Path $Path)
  if ($current.Count -ne $Baseline.Count) {
    throw 'bridge spool file count changed during fleet restore'
  }
  for ($index = 0; $index -lt $Baseline.Count; $index++) {
    if (
      [string]$current[$index].path -cne [string]$Baseline[$index].path -or
      [string]$current[$index].kind -cne [string]$Baseline[$index].kind -or
      [int64]$current[$index].length -ne [int64]$Baseline[$index].length -or
      [string]$current[$index].sha256 -cne [string]$Baseline[$index].sha256
    ) {
      throw "bridge spool inventory changed at index $index"
    }
  }
}

function New-WdBridgeSafetyBaseline {
  param(
    [Parameter(Mandatory)] [string] $RuntimeRoot,
    [Parameter(Mandatory)] [string] $SnapshotRuntimeRoot,
    [Parameter(Mandatory)] [string] $RecoveryStateRoot,
    [Parameter(Mandatory)] [string] $ToolsConflictPath,
    [Parameter(Mandatory)] [string] $WatcherConflictRoot
  )

  $runtime = Resolve-NormalizedPath -Path $RuntimeRoot
  if (-not $runtime.Equals(
      (Resolve-NormalizedPath -Path $SnapshotRuntimeRoot),
      [StringComparison]::OrdinalIgnoreCase
    )) {
    throw 'fleet and supervisor runtime roots differ'
  }
  $trustedDrive = [IO.Path]::GetPathRoot($runtime)
  [void](Assert-WdFleetPathWithoutReparse `
    -Path $runtime -TrustedRoot $trustedDrive -ExpectedType Directory)
  $canonical = Join-Path $runtime 'shared\events.jsonl'
  $spool = Join-Path $runtime 'spool'
  [void](Assert-WdFleetPathWithoutReparse `
    -Path $canonical -TrustedRoot $runtime -ExpectedType Leaf)
  [void](Assert-WdFleetPathWithoutReparse `
    -Path $spool -TrustedRoot $runtime -ExpectedType Directory)

  $recovery = Resolve-NormalizedPath -Path $RecoveryStateRoot
  [void](Assert-WdFleetPathWithoutReparse `
    -Path $recovery `
    -TrustedRoot ([IO.Path]::GetPathRoot($recovery)) `
    -ExpectedType Directory)
  $toolsConflict = Resolve-NormalizedPath -Path $ToolsConflictPath
  $watcherConflicts = Resolve-NormalizedPath -Path $WatcherConflictRoot
  foreach ($candidate in @($toolsConflict, $watcherConflicts)) {
    if (-not $candidate.StartsWith(
        ($recovery + '\'),
        [StringComparison]::OrdinalIgnoreCase
      )) {
      throw "fleet conflict path escapes the recovery root: $candidate"
    }
  }
  [void](Assert-WdFleetPathWithoutReparse `
    -Path $toolsConflict `
    -TrustedRoot $recovery `
    -ExpectedType Any `
    -AllowMissing)
  [void](Assert-WdFleetPathWithoutReparse `
    -Path $watcherConflicts `
    -TrustedRoot $recovery `
    -ExpectedType Directory `
    -AllowMissing)

  $baseline = [pscustomobject]@{
    runtime_root = $runtime
    recovery_root = $recovery
    canonical = Get-WdBridgePrefixSnapshot -Path $canonical
    spool_path = $spool
    spool = @(Get-WdSpoolInventory -Path $spool)
    tools_conflict_path = $toolsConflict
    watcher_conflict_root = $watcherConflicts
  }
  Assert-WdBridgeSafetyBaseline -Baseline $baseline
  return $baseline
}

function Assert-WdBridgeSafetyBaseline {
  param([Parameter(Mandatory)] $Baseline)

  $runtime = [string]$Baseline.runtime_root
  $recovery = [string]$Baseline.recovery_root
  [void](Assert-WdFleetPathWithoutReparse `
    -Path $runtime `
    -TrustedRoot ([IO.Path]::GetPathRoot($runtime)) `
    -ExpectedType Directory)
  [void](Assert-WdFleetPathWithoutReparse `
    -Path ([string]$Baseline.canonical.path) `
    -TrustedRoot $runtime `
    -ExpectedType Leaf)
  [void](Assert-WdFleetPathWithoutReparse `
    -Path ([string]$Baseline.spool_path) `
    -TrustedRoot $runtime `
    -ExpectedType Directory)
  [void](Assert-WdFleetPathWithoutReparse `
    -Path $recovery `
    -TrustedRoot ([IO.Path]::GetPathRoot($recovery)) `
    -ExpectedType Directory)
  [void](Assert-WdFleetPathWithoutReparse `
    -Path ([string]$Baseline.tools_conflict_path) `
    -TrustedRoot $recovery `
    -ExpectedType Any `
    -AllowMissing)
  [void](Assert-WdFleetPathWithoutReparse `
    -Path ([string]$Baseline.watcher_conflict_root) `
    -TrustedRoot $recovery `
    -ExpectedType Directory `
    -AllowMissing)
  if (Test-Path -LiteralPath ([string]$Baseline.tools_conflict_path)) {
    throw (
      'Tools replacement conflict appeared during fleet restore: ' +
      [string]$Baseline.tools_conflict_path
    )
  }
  $watcherRoot = [string]$Baseline.watcher_conflict_root
  if (Test-Path -LiteralPath $watcherRoot) {
    $children = @(
      Get-ChildItem -LiteralPath $watcherRoot -Force -ErrorAction Stop
    )
    if ($children.Count -gt 0) {
      throw "watcher replacement conflict evidence appeared: $watcherRoot"
    }
  }
  Assert-WdBridgePrefixPreserved -Baseline $Baseline.canonical
  Assert-WdSpoolInventoryExact `
    -Path ([string]$Baseline.spool_path) `
    -Baseline @($Baseline.spool)
}

function ConvertTo-UtcDateTimeOffset {
  param(
    [Parameter(Mandatory)] $Value,
    [Parameter(Mandatory)] [string] $Label
  )

  if ($Value -is [DateTimeOffset]) {
    return ([DateTimeOffset]$Value).ToUniversalTime()
  }
  if ($Value -is [DateTime]) {
    $dateTime = [DateTime]$Value
    if ($dateTime.Kind -eq [DateTimeKind]::Unspecified) {
      $dateTime = [DateTime]::SpecifyKind($dateTime, [DateTimeKind]::Utc)
    }
    return ([DateTimeOffset]$dateTime).ToUniversalTime()
  }
  $parsed = [DateTimeOffset]::MinValue
  $styles = (
    [Globalization.DateTimeStyles]::AssumeUniversal -bor
    [Globalization.DateTimeStyles]::AdjustToUniversal
  )
  if (-not [DateTimeOffset]::TryParse(
      [string]$Value,
      [Globalization.CultureInfo]::InvariantCulture,
      $styles,
      [ref]$parsed
    )) {
    throw "$Label is not a valid timestamp"
  }
  return $parsed.ToUniversalTime()
}

function Test-WdJsonBooleanTrue {
  param(
    [Parameter(Mandatory)] $Object,
    [Parameter(Mandatory)] [string] $Name
  )

  $property = $Object.PSObject.Properties[$Name]
  return (
    $null -ne $property -and
    $property.Value -is [bool] -and
    $property.Value -ceq $true
  )
}

function Test-WdJsonIntegerRange {
  param(
    [Parameter(Mandatory)] $Object,
    [Parameter(Mandatory)] [string] $Name,
    [Parameter(Mandatory)] [int64] $Minimum,
    [Parameter(Mandatory)] [int64] $Maximum
  )

  $property = $Object.PSObject.Properties[$Name]
  if ($null -eq $property) { return $false }
  $value = $property.Value
  if ($value -isnot [int] -and $value -isnot [int64]) { return $false }
  $number = [int64]$value
  return $number -ge $Minimum -and $number -le $Maximum
}

function Read-NonEmptyFile {
  param(
    [Parameter(Mandatory)] [string] $Path,
    [Parameter(Mandatory)] [string] $Label
  )
  if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    throw "$Label is missing: $Path"
  }
  $text = Get-Content -LiteralPath $Path -Raw -ErrorAction Stop
  if ([string]::IsNullOrWhiteSpace($text)) {
    throw "$Label is empty: $Path"
  }
  return $text
}

function Resolve-WdFleetGitApplication {
  param([Parameter(Mandatory)] [string] $ConfiguredPath)

  if (-not [IO.Path]::IsPathRooted($ConfiguredPath)) {
    throw 'fleet Git executable path must be absolute'
  }
  $candidate = [IO.Path]::GetFullPath($ConfiguredPath)
  if ([IO.Path]::GetExtension($candidate) -cne '.exe') {
    throw 'fleet Git executable must be an .exe application'
  }
  $command = Get-Command `
    -Name $candidate `
    -CommandType Application `
    -ErrorAction Stop
  $source = [IO.Path]::GetFullPath([string]$command.Source)
  if (-not $source.Equals($candidate, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'fleet Git command is not the configured application'
  }
  [void](Assert-WdFleetPathWithoutReparse `
      -Path $candidate `
      -TrustedRoot ([IO.Path]::GetPathRoot($candidate)) `
      -ExpectedType Leaf)
  return $candidate
}

function Invoke-CheckedGit {
  param(
    [Parameter(Mandatory)] [string] $Worktree,
    [Parameter(Mandatory)] [string[]] $Arguments,
    [string] $GitExecutable = [string]$script:WdGitExecutable
  )
  $gitPath = Resolve-WdFleetGitApplication -ConfiguredPath $GitExecutable
  $savedGitEnvironment = @(
    Get-ChildItem Env: |
      Where-Object { [string]$_.Name -cmatch '^(?i:GIT_)' } |
      ForEach-Object {
        [pscustomobject]@{
          Name = [string]$_.Name
          Value = [string]$_.Value
        }
      }
  )
  $previousPreference = $ErrorActionPreference
  try {
    foreach ($entry in $savedGitEnvironment) {
      Remove-Item -LiteralPath "Env:$([string]$entry.Name)" -ErrorAction Stop
    }
    $env:GIT_CONFIG_NOSYSTEM = '1'
    $env:GIT_CONFIG_GLOBAL = 'NUL'
    $env:GIT_OPTIONAL_LOCKS = '0'
    $env:GIT_TERMINAL_PROMPT = '0'
    $ErrorActionPreference = 'Continue'
    $output = @(
      & $gitPath --no-replace-objects -C $Worktree @Arguments 2>&1
    )
    $exitCode = $LASTEXITCODE
  } finally {
    $ErrorActionPreference = $previousPreference
    foreach ($entry in @(Get-ChildItem Env: | Where-Object {
          [string]$_.Name -cmatch '^(?i:GIT_)'
        })) {
      Remove-Item -LiteralPath "Env:$([string]$entry.Name)" `
        -ErrorAction SilentlyContinue
    }
    foreach ($entry in $savedGitEnvironment) {
      [Environment]::SetEnvironmentVariable(
        [string]$entry.Name,
        [string]$entry.Value,
        [EnvironmentVariableTarget]::Process
      )
    }
  }
  if ($exitCode -ne 0) {
    throw "trusted git -C '$Worktree' $($Arguments -join ' ') failed ($exitCode): $($output -join ' ')"
  }
  return (($output -join "`n").Trim())
}

function Invoke-CheckedNative {
  param(
    [Parameter(Mandatory)] [string] $Path,
    [Parameter(Mandatory)] [string[]] $Arguments,
    [Parameter(Mandatory)] [string] $Label
  )
  $previousPreference = $ErrorActionPreference
  try {
    $ErrorActionPreference = 'Continue'
    $output = @(& $Path @Arguments 2>&1)
    $exitCode = $LASTEXITCODE
  } finally {
    $ErrorActionPreference = $previousPreference
  }
  foreach ($line in $output) {
    Write-Host ("    {0}" -f [string]$line)
  }
  if ($exitCode -ne 0) {
    throw "$Label failed with exit code $exitCode"
  }
  return (($output -join "`n").Trim())
}

function Resolve-WdNpmNativeApplication {
  param([Parameter(Mandatory)] [ValidateSet('codex.cmd', 'claude.cmd')] [string] $Name)

  $roamingRoot = [Environment]::GetFolderPath(
    [Environment+SpecialFolder]::ApplicationData
  )
  if ([string]::IsNullOrWhiteSpace($roamingRoot)) {
    throw 'roaming application-data root is unavailable'
  }
  $relative = if ($Name -ceq 'codex.cmd') {
    'npm\node_modules\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe'
  } else {
    'npm\node_modules\@anthropic-ai\claude-code\bin\claude.exe'
  }
  $candidate = [IO.Path]::GetFullPath((Join-Path $roamingRoot $relative))
  [void](Assert-WdFleetPathWithoutReparse `
      -Path $candidate `
      -TrustedRoot ([IO.Path]::GetPathRoot($candidate)) `
      -ExpectedType Leaf)
  $command = Get-Command `
    -Name $candidate `
    -CommandType Application `
    -ErrorAction Stop
  if (-not ([IO.Path]::GetFullPath([string]$command.Source)).Equals(
      $candidate,
      [StringComparison]::OrdinalIgnoreCase
    )) {
    throw "$Name did not resolve to its trusted npm-native application"
  }
  return $candidate
}

function Resolve-WdNpmUpdateShim {
  param([Parameter(Mandatory)] [ValidateSet('codex.cmd', 'claude.cmd')] [string] $Name)

  $roamingRoot = [Environment]::GetFolderPath(
    [Environment+SpecialFolder]::ApplicationData
  )
  if ([string]::IsNullOrWhiteSpace($roamingRoot)) {
    throw 'roaming application-data root is unavailable'
  }
  $candidate = [IO.Path]::GetFullPath((Join-Path $roamingRoot ("npm\{0}" -f $Name)))
  [void](Assert-WdFleetPathWithoutReparse `
      -Path $candidate `
      -TrustedRoot ([IO.Path]::GetPathRoot($candidate)) `
      -ExpectedType Leaf)
  $command = Get-Command `
    -Name $candidate `
    -CommandType Application `
    -ErrorAction Stop
  if (-not ([IO.Path]::GetFullPath([string]$command.Source)).Equals(
      $candidate,
      [StringComparison]::OrdinalIgnoreCase
    )) {
    throw "$Name did not resolve to its trusted npm update shim"
  }
  return $candidate
}

function Resolve-WdWindowsTerminalApplication {
  $packages = @(
    Appx\Get-AppxPackage `
      -Name Microsoft.WindowsTerminal `
      -ErrorAction Stop |
      Where-Object {
        [string]$_.Name -ceq 'Microsoft.WindowsTerminal' -and
        [string]$_.PackageFamilyName -ceq
          'Microsoft.WindowsTerminal_8wekyb3d8bbwe' -and
        [string]$_.PublisherId -ceq '8wekyb3d8bbwe' -and
        [string]$_.Status -ceq 'Ok' -and
        [string]$_.SignatureKind -ceq 'Store'
      }
  )
  if ($packages.Count -ne 1) {
    throw 'expected exactly one healthy Store Windows Terminal package'
  }
  $programFiles = [Environment]::GetFolderPath(
    [Environment+SpecialFolder]::ProgramFiles
  )
  $windowsAppsRoot = [IO.Path]::GetFullPath(
    (Join-Path $programFiles 'WindowsApps')
  ).TrimEnd('\')
  $installRoot = [IO.Path]::GetFullPath(
    [string]$packages[0].InstallLocation
  ).TrimEnd('\')
  if (-not $installRoot.StartsWith(
      $windowsAppsRoot + '\',
      [StringComparison]::OrdinalIgnoreCase
    )) {
    throw 'Windows Terminal package escaped the protected WindowsApps root'
  }
  $candidate = [IO.Path]::GetFullPath((Join-Path $installRoot 'wt.exe'))
  [void](Assert-WdFleetPathWithoutReparse `
      -Path $candidate `
      -TrustedRoot ([IO.Path]::GetPathRoot($candidate)) `
      -ExpectedType Leaf)
  $command = Get-Command `
    -Name $candidate `
    -CommandType Application `
    -ErrorAction Stop
  if (-not ([IO.Path]::GetFullPath([string]$command.Source)).Equals(
      $candidate,
      [StringComparison]::OrdinalIgnoreCase
    )) {
    throw 'Windows Terminal did not resolve to the trusted Store application'
  }
  return $candidate
}

function Resolve-ApplicationPath {
  param([Parameter(Mandatory)] [string] $Name)

  if ($Name -cin @('codex.cmd', 'claude.cmd')) {
    return Resolve-WdNpmNativeApplication -Name $Name
  }
  if ($Name -ceq 'wt.exe') {
    return Resolve-WdWindowsTerminalApplication
  }
  throw "unsupported trusted reboot application: $Name"
}

function Test-ContainsApplySwitch {
  param([AllowEmptyString()] [string] $Text)
  return $Text -match (
    '(?i)(?:^|[\s"''])-(?:a|ap|app|appl|apply)' +
    '(?=[:\s"'']|$)'
  )
}

function Test-NamedCommandLineArgument {
  param(
    [AllowEmptyString()] [string] $CommandLine,
    [Parameter(Mandatory)] [string] $Name,
    [Parameter(Mandatory)] [string] $Value
  )

  if ([string]::IsNullOrWhiteSpace($CommandLine)) {
    return $false
  }
  $pattern = '(?i)(?:^|\s)-{0}\s+(?:"{1}"|{1})(?:\s|$)' -f
    [regex]::Escape($Name),
    [regex]::Escape($Value)
  return $CommandLine -match $pattern
}

function Test-DirectLegacyDriverAction {
  param(
    [AllowEmptyString()] [string] $Execute,
    [AllowEmptyString()] [string] $Arguments,
    [Parameter(Mandatory)] [string] $ExpectedScript
  )
  $stablePowerShell = [IO.Path]::Combine(
    [Environment]::SystemDirectory,
    'WindowsPowerShell',
    'v1.0',
    'powershell.exe'
  )
  if (
    -not $Execute.Equals(
      'powershell.exe',
      [System.StringComparison]::OrdinalIgnoreCase
    ) -and
    -not $Execute.Equals(
      $stablePowerShell,
      [System.StringComparison]::OrdinalIgnoreCase
    )
  ) {
    return $false
  }
  $escapedScript = [Regex]::Escape($ExpectedScript)
  $safeArguments = (
    '^(?i:-NoProfile\s+-ExecutionPolicy\s+Bypass\s+-File\s+' +
    '(?:"{0}"|{0})\s+-Loop\s+-PollSeconds\s+120)\s*$'
  ) -f $escapedScript
  return $Arguments -match $safeArguments
}

function Get-OptionalScheduledTask {
  param([Parameter(Mandatory)] [string] $TaskName)
  try {
    return Get-ScheduledTask `
      -TaskName $TaskName `
      -TaskPath '\' `
      -ErrorAction Stop
  } catch {
    if (
      [string]$_.FullyQualifiedErrorId -like 'CmdletizationQuery_NotFound*' -or
      $_.CategoryInfo.Category -eq [Management.Automation.ErrorCategory]::ObjectNotFound
    ) {
      return $null
    }
    throw
  }
}

function Test-WdSupervisorTaskActionExact {
  param(
    [Parameter(Mandatory)] $Task,
    [Parameter(Mandatory)] [string] $ExpectedExecutable,
    [Parameter(Mandatory)] [string] $ExpectedArguments,
    [Parameter(Mandatory)] [string] $ExpectedWorkingDirectory
  )

  $actions = @($Task.Actions)
  if ($actions.Count -ne 1) {
    return $false
  }
  $action = $actions[0]
  return (
    ([string]$action.Execute).Equals(
      $ExpectedExecutable,
      [System.StringComparison]::OrdinalIgnoreCase
    ) -and
    [string]$action.Arguments -ceq $ExpectedArguments -and
    [string]$action.WorkingDirectory -ceq $ExpectedWorkingDirectory
  )
}

function Get-WdSingleScheduledTask {
  param([Parameter(Mandatory)] [string] $TaskName)

  $tasks = @(
    Get-ScheduledTask `
      -TaskName $TaskName `
      -TaskPath '\' `
      -ErrorAction Stop
  )
  if ($tasks.Count -ne 1 -or [string]$tasks[0].TaskPath -cne '\') {
    throw "$TaskName must resolve to exactly one root-path scheduled task"
  }
  return $tasks[0]
}

function Get-WdAccountSid {
  param([Parameter(Mandatory)] [string] $AccountName)

  try {
    $account = New-Object Security.Principal.NTAccount($AccountName)
    return [string]$account.Translate(
      [Security.Principal.SecurityIdentifier]
    ).Value
  } catch {
    throw "scheduled-task principal cannot be resolved to a SID: $AccountName"
  }
}

function Test-WdSupervisorTaskEnvelopeExact {
  param(
    [Parameter(Mandatory)] $Task,
    [Parameter(Mandatory)] [string] $ExpectedExecutable,
    [Parameter(Mandatory)] [string] $ExpectedArguments,
    [Parameter(Mandatory)] [string] $ExpectedWorkingDirectory,
    [Parameter(Mandatory)] [string] $ExpectedPrincipalSid,
    [Parameter(Mandatory)] [string] $ExpectedStartBoundary
  )

  if (-not (Test-WdSupervisorTaskActionExact `
      -Task $Task `
      -ExpectedExecutable $ExpectedExecutable `
      -ExpectedArguments $ExpectedArguments `
      -ExpectedWorkingDirectory $ExpectedWorkingDirectory
    )) {
    return $false
  }
  if (
    [string]$Task.TaskPath -cne '\' -or
    (Get-WdAccountSid -AccountName ([string]$Task.Principal.UserId)) -cne
      $ExpectedPrincipalSid -or
    [string]$Task.Principal.LogonType -cne 'Interactive' -or
    [string]$Task.Principal.RunLevel -cne 'Limited' -or
    [string]$Task.Settings.MultipleInstances -cne 'IgnoreNew' -or
    -not [bool]$Task.Settings.AllowDemandStart -or
    -not [bool]$Task.Settings.StartWhenAvailable -or
    -not [bool]$Task.Settings.Hidden -or
    [string]$Task.Settings.ExecutionTimeLimit -cne 'PT5M'
  ) {
    return $false
  }
  $triggers = @($Task.Triggers)
  if ($triggers.Count -ne 1) {
    return $false
  }
  $trigger = $triggers[0]
  return (
    [string]$trigger.CimClass.CimClassName -ceq 'MSFT_TaskTimeTrigger' -and
    [bool]$trigger.Enabled -and
    [string]$trigger.StartBoundary -ceq $ExpectedStartBoundary -and
    [string]$trigger.Repetition.Interval -ceq 'PT30M' -and
    [string]$trigger.Repetition.Duration -ceq 'P3650D' -and
    [bool]$trigger.Repetition.StopAtDurationEnd
  )
}

function Get-WdSupervisorTaskActivationPlan {
  param([Parameter(Mandatory)] $Task)

  $enabled = [bool]$Task.Settings.Enabled
  $state = [string]$Task.State
  if ($enabled -and $state -ceq 'Disabled') {
    throw 'WD-Supervisor task reports enabled=true with Disabled state'
  }
  if (-not $enabled -and $state -cne 'Disabled') {
    throw "WD-Supervisor task reports enabled=false with unexpected state '$state'"
  }
  return [pscustomobject]@{
    initially_enabled = $enabled
    enable_after_restore = -not $enabled
    summary = if ($enabled) {
      "already enabled; state=$state"
    } else {
      'held Disabled; Apply will enable only after verified fleet restore'
    }
  }
}

function Set-WdSupervisorTaskHeld {
  param(
    [Parameter(Mandatory)] [string] $TaskName,
    [Parameter(Mandatory)] [string] $ExpectedExecutable,
    [Parameter(Mandatory)] [string] $ExpectedArguments,
    [Parameter(Mandatory)] [string] $ExpectedWorkingDirectory,
    [Parameter(Mandatory)] [string] $ExpectedPrincipalSid,
    [Parameter(Mandatory)] [string] $ExpectedStartBoundary
  )

  $taskBeforeDisable = Get-WdSingleScheduledTask -TaskName $TaskName
  $mustStopActiveInstance = [string]$taskBeforeDisable.State -in @(
    'Running',
    'Queued',
    'Unknown'
  )
  [void](Disable-ScheduledTask `
      -TaskName $TaskName `
      -TaskPath '\' `
      -ErrorAction Stop)
  $task = Get-WdSingleScheduledTask -TaskName $TaskName
  if ([string]$task.State -in @('Running', 'Queued', 'Unknown')) {
    $mustStopActiveInstance = $true
  }
  if ($mustStopActiveInstance) {
    [void](Stop-ScheduledTask `
        -TaskName $TaskName `
        -TaskPath '\' `
        -ErrorAction Stop)
  }
  $deadline = (Get-Date).AddSeconds(30)
  do {
    $task = Get-WdSingleScheduledTask -TaskName $TaskName
    if (
      -not [bool]$task.Settings.Enabled -and
      [string]$task.State -ceq 'Disabled'
    ) {
      break
    }
    Start-Sleep -Milliseconds 250
  } while ((Get-Date) -lt $deadline)
  if (
    [bool]$task.Settings.Enabled -or
    [string]$task.State -cne 'Disabled' -or
    -not (Test-WdSupervisorTaskEnvelopeExact `
      -Task $task `
      -ExpectedExecutable $ExpectedExecutable `
      -ExpectedArguments $ExpectedArguments `
      -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
      -ExpectedPrincipalSid $ExpectedPrincipalSid `
      -ExpectedStartBoundary $ExpectedStartBoundary)
  ) {
    throw 'WD-Supervisor could not be returned to exact Disabled containment'
  }
}

function Enable-WdSupervisorTaskAfterRestore {
  param(
    [Parameter(Mandatory)] [string] $TaskName,
    [Parameter(Mandatory)] [string] $ExpectedExecutable,
    [Parameter(Mandatory)] [string] $ExpectedArguments,
    [Parameter(Mandatory)] [string] $ExpectedWorkingDirectory,
    [Parameter(Mandatory)] [string] $ExpectedPrincipalSid,
    [Parameter(Mandatory)] [string] $ExpectedStartBoundary,
    [ValidateRange(10, 300)] [int] $WaitSeconds = 120
  )

  $changed = $false
  try {
    $task = Get-WdSingleScheduledTask -TaskName $TaskName
    if (-not (Test-WdSupervisorTaskEnvelopeExact `
        -Task $task `
        -ExpectedExecutable $ExpectedExecutable `
        -ExpectedArguments $ExpectedArguments `
        -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
        -ExpectedPrincipalSid $ExpectedPrincipalSid `
        -ExpectedStartBoundary $ExpectedStartBoundary
      )) {
      throw 'Tools supervisor action changed before activation'
    }
    $plan = Get-WdSupervisorTaskActivationPlan -Task $task
    $changed = [bool]$plan.enable_after_restore
    $healthStartedUtc = [DateTime]::UtcNow
    if ($changed) {
      [void](Enable-ScheduledTask `
          -TaskName $TaskName `
          -TaskPath '\' `
          -ErrorAction Stop)
    }

    $providerDeadline = (Get-Date).AddSeconds(10)
    do {
      $verified = Get-WdSingleScheduledTask -TaskName $TaskName
      if (
        [bool]$verified.Settings.Enabled -and
        [string]$verified.State -cne 'Disabled'
      ) {
        break
      }
      Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $providerDeadline)
    if (
      -not [bool]$verified.Settings.Enabled -or
      [string]$verified.State -ceq 'Disabled' -or
      -not (Test-WdSupervisorTaskEnvelopeExact `
        -Task $verified `
        -ExpectedExecutable $ExpectedExecutable `
        -ExpectedArguments $ExpectedArguments `
        -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
        -ExpectedPrincipalSid $ExpectedPrincipalSid `
        -ExpectedStartBoundary $ExpectedStartBoundary)
    ) {
      throw 'Tools supervisor activation verification failed'
    }

    # Demand-start the exact task once even if StartWhenAvailable already
    # started it. MultipleInstances=IgnoreNew keeps the race idempotent, and a
    # fresh LastRunTime/result proves the registered scheduler path itself.
    [void](Start-ScheduledTask `
        -TaskName $TaskName `
        -TaskPath '\' `
        -ErrorAction Stop)
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    do {
      Start-Sleep -Milliseconds 250
      $verified = Get-WdSingleScheduledTask -TaskName $TaskName
      $taskInfo = Get-ScheduledTaskInfo `
        -TaskName $TaskName `
        -TaskPath '\' `
        -ErrorAction Stop
      $lastRunUtc = ([DateTime]$taskInfo.LastRunTime).ToUniversalTime()
      $terminal = [string]$verified.State -ceq 'Ready'
      $freshRun = $lastRunUtc -ge $healthStartedUtc.AddSeconds(-2)
    } while ((-not $terminal -or -not $freshRun) -and (Get-Date) -lt $deadline)
    if (
      -not $terminal -or
      -not $freshRun -or
      [int64]$taskInfo.LastTaskResult -ne 0 -or
      -not [bool]$verified.Settings.Enabled -or
      [string]$verified.State -cne 'Ready' -or
      -not (Test-WdSupervisorTaskEnvelopeExact `
        -Task $verified `
        -ExpectedExecutable $ExpectedExecutable `
        -ExpectedArguments $ExpectedArguments `
        -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
        -ExpectedPrincipalSid $ExpectedPrincipalSid `
        -ExpectedStartBoundary $ExpectedStartBoundary)
    ) {
      throw (
        'Tools supervisor scheduled-path health proof failed: ' +
        "state=$([string]$verified.State) result=$([string]$taskInfo.LastTaskResult)"
      )
    }
    return [pscustomobject]@{
      changed = $changed
      state = [string]$verified.State
      last_run_utc = $lastRunUtc.ToString('o')
      last_task_result = [int64]$taskInfo.LastTaskResult
    }
  } catch {
    $activationFailure = $_
    try {
      Set-WdSupervisorTaskHeld `
        -TaskName $TaskName `
        -ExpectedExecutable $ExpectedExecutable `
        -ExpectedArguments $ExpectedArguments `
        -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
        -ExpectedPrincipalSid $ExpectedPrincipalSid `
        -ExpectedStartBoundary $ExpectedStartBoundary
    } catch {
      throw (
        "{0}; WD-Supervisor fail-closed containment also failed: {1}" -f
          $activationFailure.Exception.Message,
          $_.Exception.Message
      )
    }
    throw $activationFailure
  }
}

function Invoke-WdSupervisorTaskBootstrapHeld {
  param(
    [Parameter(Mandatory)] [string] $TaskName,
    [Parameter(Mandatory)] [string] $ExpectedExecutable,
    [Parameter(Mandatory)] [string] $ExpectedArguments,
    [Parameter(Mandatory)] [string] $ExpectedWorkingDirectory,
    [Parameter(Mandatory)] [string] $ExpectedPrincipalSid,
    [Parameter(Mandatory)] [string] $ExpectedStartBoundary,
    [ValidateRange(10, 300)] [int] $WaitSeconds = 120
  )

  $bootstrapFailure = $null
  $result = $null
  try {
    # Auto runs elevated for Task Scheduler mutation, while WD-Supervisor
    # deliberately runs as the interactive user at RunLevel=Limited. Processes
    # launched directly by the elevated parent are opaque to the recurring
    # Limited supervisor, which can then create duplicate exact generations.
    # Bootstrap through the registered task and return it to HOLD until every
    # interactive lane has completed its own attested restore.
    Set-WdSupervisorTaskHeld `
      -TaskName $TaskName `
      -ExpectedExecutable $ExpectedExecutable `
      -ExpectedArguments $ExpectedArguments `
      -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
      -ExpectedPrincipalSid $ExpectedPrincipalSid `
      -ExpectedStartBoundary $ExpectedStartBoundary

    $healthStartedUtc = [DateTime]::UtcNow
    [void](Enable-ScheduledTask `
        -TaskName $TaskName `
        -TaskPath '\' `
        -ErrorAction Stop)
    $enabledDeadline = (Get-Date).AddSeconds(10)
    do {
      $verified = Get-WdSingleScheduledTask -TaskName $TaskName
      if (
        [bool]$verified.Settings.Enabled -and
        [string]$verified.State -cne 'Disabled'
      ) {
        break
      }
      Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $enabledDeadline)
    if (
      -not [bool]$verified.Settings.Enabled -or
      [string]$verified.State -ceq 'Disabled' -or
      -not (Test-WdSupervisorTaskEnvelopeExact `
        -Task $verified `
        -ExpectedExecutable $ExpectedExecutable `
        -ExpectedArguments $ExpectedArguments `
        -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
        -ExpectedPrincipalSid $ExpectedPrincipalSid `
        -ExpectedStartBoundary $ExpectedStartBoundary)
    ) {
      throw 'Tools supervisor bootstrap enable verification failed'
    }

    [void](Start-ScheduledTask `
        -TaskName $TaskName `
        -TaskPath '\' `
        -ErrorAction Stop)
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    do {
      Start-Sleep -Milliseconds 250
      $verified = Get-WdSingleScheduledTask -TaskName $TaskName
      $taskInfo = Get-ScheduledTaskInfo `
        -TaskName $TaskName `
        -TaskPath '\' `
        -ErrorAction Stop
      $lastRunUtc = ([DateTime]$taskInfo.LastRunTime).ToUniversalTime()
      $terminal = [string]$verified.State -ceq 'Ready'
      $freshRun = $lastRunUtc -ge $healthStartedUtc.AddSeconds(-2)
    } while ((-not $terminal -or -not $freshRun) -and (Get-Date) -lt $deadline)
    if (
      -not $terminal -or
      -not $freshRun -or
      [int64]$taskInfo.LastTaskResult -ne 0 -or
      -not [bool]$verified.Settings.Enabled -or
      [string]$verified.State -cne 'Ready' -or
      -not (Test-WdSupervisorTaskEnvelopeExact `
        -Task $verified `
        -ExpectedExecutable $ExpectedExecutable `
        -ExpectedArguments $ExpectedArguments `
        -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
        -ExpectedPrincipalSid $ExpectedPrincipalSid `
        -ExpectedStartBoundary $ExpectedStartBoundary)
    ) {
      throw (
        'Tools supervisor Limited bootstrap proof failed: ' +
        "state=$([string]$verified.State) result=$([string]$taskInfo.LastTaskResult)"
      )
    }
    $result = [pscustomobject]@{
      state = [string]$verified.State
      last_run_utc = $lastRunUtc.ToString('o')
      last_task_result = [int64]$taskInfo.LastTaskResult
    }
  } catch {
    $bootstrapFailure = $_
  }

  try {
    Set-WdSupervisorTaskHeld `
      -TaskName $TaskName `
      -ExpectedExecutable $ExpectedExecutable `
      -ExpectedArguments $ExpectedArguments `
      -ExpectedWorkingDirectory $ExpectedWorkingDirectory `
      -ExpectedPrincipalSid $ExpectedPrincipalSid `
      -ExpectedStartBoundary $ExpectedStartBoundary
  } catch {
    if ($null -ne $bootstrapFailure) {
      throw (
        "{0}; bootstrap HOLD containment also failed: {1}" -f
          $bootstrapFailure.Exception.Message,
          $_.Exception.Message
      )
    }
    throw
  }
  if ($null -ne $bootstrapFailure) {
    throw $bootstrapFailure
  }
  return $result
}

function Get-AllProcessSnapshots {
  return @(
    Get-CimInstance Win32_Process -ErrorAction Stop |
      Where-Object {
        $_.ProcessId -ne $PID -and
        $_.CommandLine -and
        $_.Name -match '^(powershell|pwsh)\.exe$'
      }
  )
}

function Test-WdCommandLineSwitchSequenceExact {
  param(
    [AllowEmptyString()] [string] $CommandLine,
    [Parameter(Mandatory)] [string[]] $Expected
  )

  if ([string]::IsNullOrWhiteSpace($CommandLine)) { return $false }
  $actual = @(
    [regex]::Matches(
      $CommandLine,
      '(?i)(?:^|\s)-([a-z][a-z0-9-]*)(?=\s|$)'
    ) | ForEach-Object { [string]$_.Groups[1].Value.ToLowerInvariant() }
  )
  if ($actual.Count -ne $Expected.Count) { return $false }
  for ($index = 0; $index -lt $Expected.Count; $index++) {
    if ($actual[$index] -cne $Expected[$index].ToLowerInvariant()) {
      return $false
    }
  }
  return $true
}

function Get-WdCodexPromptWatcherState {
  param(
    [AllowEmptyCollection()] [object[]] $Processes,
    [Parameter(Mandatory)] [string] $WatcherScript,
    [Parameter(Mandatory)] [string] $TargetTitle,
    [Parameter(Mandatory)] [string] $LogPath,
    [Parameter(Mandatory)] [string] $ExpectedExecutable
  )

  $watcherFull = [IO.Path]::GetFullPath($WatcherScript)
  $logFull = [IO.Path]::GetFullPath($LogPath)
  $executableFull = [IO.Path]::GetFullPath($ExpectedExecutable)
  $watcherMarker = [IO.Path]::GetFileName($watcherFull)
  $candidates = @(
    $Processes | Where-Object {
      $commandLine = [string]$_.CommandLine
      $commandLine.IndexOf(
        $watcherMarker,
        [StringComparison]::OrdinalIgnoreCase
      ) -ge 0 -and
      (Test-NamedCommandLineArgument `
        -CommandLine $commandLine `
        -Name 'TabTitle' `
        -Value $TargetTitle)
    }
  )
  $expectedSwitches = @(
    'noprofile',
    'executionpolicy',
    'file',
    'allowall',
    'noallnighter',
    'tabtitle',
    'logpath'
  )
  $exact = @(
    $candidates | Where-Object {
      $commandLine = [string]$_.CommandLine
      $executablePath = [string]$_.ExecutablePath
      -not [string]::IsNullOrWhiteSpace($executablePath) -and
      ([IO.Path]::GetFullPath($executablePath)).Equals(
        $executableFull,
        [StringComparison]::OrdinalIgnoreCase
      ) -and
      (Test-NamedCommandLineArgument `
        -CommandLine $commandLine `
        -Name 'ExecutionPolicy' `
        -Value 'Bypass') -and
      (Test-NamedCommandLineArgument `
        -CommandLine $commandLine `
        -Name 'File' `
        -Value $watcherFull) -and
      (Test-NamedCommandLineArgument `
        -CommandLine $commandLine `
        -Name 'TabTitle' `
        -Value $TargetTitle) -and
      (Test-NamedCommandLineArgument `
        -CommandLine $commandLine `
        -Name 'LogPath' `
        -Value $logFull) -and
      (Test-WdCommandLineSwitchSequenceExact `
        -CommandLine $commandLine `
        -Expected $expectedSwitches)
    }
  )

  $action = if ($candidates.Count -eq 0) {
    'launch'
  } elseif ($candidates.Count -eq 1 -and $exact.Count -eq 1) {
    'current'
  } else {
    'conflict'
  }
  return [pscustomobject]@{
    action = $action
    candidates = @($candidates)
    exact = @($exact)
    summary = switch ($action) {
      'launch' { 'would launch one canonical Lead prompt watcher' }
      'current' { "one canonical Lead prompt watcher is already running (PID $([int]$exact[0].ProcessId))" }
      default {
        "ambiguous Lead prompt watcher set: candidates=$($candidates.Count) exact=$($exact.Count)"
      }
    }
  }
}

function Get-WdLeadPromptWatcherPolicy {
  param(
    [Parameter(Mandatory)] $Lane,
    [Parameter(Mandatory)] $WatcherState
  )
  if ([string]$Lane.agent -cne 'codex-lead-1' -or
      [string]$Lane.cli -cne 'codex.cmd') {
    throw 'Lead prompt-watcher policy requires the canonical Codex Lead lane'
  }
  $mode = 'interactive'
  if ($Lane.PSObject.Properties.Name -contains 'turn_mode') {
    $mode = [string]$Lane.turn_mode
  }
  if ($mode -cnotin @('interactive', 'managed')) {
    throw 'Lead prompt-watcher policy received an unsupported turn mode'
  }
  $action = [string]$WatcherState.action
  if ($action -cnotin @('launch', 'current', 'conflict')) {
    throw 'Lead prompt-watcher policy received an unknown watcher state'
  }
  $nativeConversation = $Lane.PSObject.Properties.Name -contains 'native_resume_policy' -and
    [string]$Lane.native_resume_policy -ceq 'recorded_conversation'
  if ($mode -ceq 'managed' -or $nativeConversation) {
    if ($action -cne 'launch') {
      throw 'Managed Lead requires no UI prompt watcher; close the identified legacy watcher through a controlled handoff, never terminate an ambiguous process'
    }
    return [pscustomobject]@{
      required = $false
      summary = 'disabled; Lead uses explicit native permissions without a UI approval watcher'
    }
  }
  if ($action -ceq 'conflict') {
    throw "Codex Lead prompt watcher conflict: $($WatcherState.summary)"
  }
  return [pscustomobject]@{ required = $true; summary = [string]$WatcherState.summary }
}

function Get-LaneProcesses {
  param(
    [Parameter(Mandatory)] $Lane,
    [Parameter(Mandatory)] [object[]] $Processes,
    [string] $ParserSourcePath = (Join-Path $PSScriptRoot 'wd_supervisor.ps1'),
    [switch] $AllowUnpinnedParser
  )
  # Reuse the supervisor's tested Win32 argv/PowerShell host parser without
  # executing its top-level runtime actions. The bundle preflight verifies this
  # sibling source. Import only these pure parser definitions into local scope.
  $parserTokens = $null
  $parserErrors = $null
  $parserManifest = Join-Path (Split-Path -Parent $ParserSourcePath) 'deployment-manifest.json'
  if (Test-Path -LiteralPath $parserManifest -PathType Leaf) {
    $manifestBytes = Read-Utf8FleetSnapshot -Path $parserManifest
    if ([string]$manifestBytes.Hash -cne [string]$bundleManifestAnchor) { throw 'fleet parser manifest anchor mismatch' }
    $parserDeployment = $manifestBytes.Text | ConvertFrom-Json -ErrorAction Stop
    $parserPin = $parserDeployment.files.PSObject.Properties['wd_supervisor.ps1']
    $parserSource = Read-Utf8FleetSnapshot -Path $ParserSourcePath
    if ($null -eq $parserPin -or [string]$parserSource.Hash -cne [string]$parserPin.Value) { throw 'fleet parser source hash mismatch' }
    $parserAst = [Management.Automation.Language.Parser]::ParseInput(
      [string]$parserSource.Text, [ref]$parserTokens, [ref]$parserErrors
    )
  } else {
    if (-not $AllowUnpinnedParser) { throw 'fleet parser deployment manifest is missing' }
    $parserAst = [Management.Automation.Language.Parser]::ParseFile(
      $ParserSourcePath, [ref]$parserTokens, [ref]$parserErrors
    )
  }
  if ($parserErrors.Count) { throw 'fleet process parser source is invalid' }
  foreach ($name in @(
      'Initialize-WdSupervisorCommandLineParser',
      'ConvertFrom-WdWindowsCommandLine',
      'Test-WdPowerShellSwitchToken',
      'Test-WdPowerShellHostOptionToken',
      'Get-WdPowerShellHostKind',
      'Test-WdPowerShellFileSwitchToken',
      'Test-WdEncodedCommandValue',
      'Get-WdPowerShellFileInvocation'
    )) {
    $definitions = @($parserAst.FindAll({ param($node)
      $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
      $node.Name -ceq $name
    }, $true))
    if ($definitions.Count -ne 1) { throw "fleet process parser missing or ambiguous: $name" }
    . ([scriptblock]::Create($definitions[0].Extent.Text))
  }
  return @(
    $Processes | Where-Object {
      $hostKind = 'Auto'
      if ($null -ne $_.PSObject.Properties['Name']) {
        if ([string]$_.Name -ieq 'powershell.exe') { $hostKind = 'WindowsPowerShell' }
        elseif ([string]$_.Name -ieq 'pwsh.exe') { $hostKind = 'Pwsh' }
        else { return $false }
      }
      $invocation = Get-WdPowerShellFileInvocation -CommandLine ([string]$_.CommandLine) -HostKind $hostKind
      if ($null -eq $invocation) { return $false }
      $leaf = ([string]$invocation.script_path -split '[\\/]')[-1]
      if ($leaf -ieq 'start-wd-agent.ps1') {
        for ($index = [int]$invocation.file_index + 2;
             $index + 1 -lt $invocation.arguments.Count; $index++) {
          if ([string]$invocation.arguments[$index] -ieq '-Agent' -and
              [string]$invocation.arguments[$index + 1] -ieq [string]$Lane.agent) {
            return $true
          }
        }
        return $false
      }
      return $leaf -iin @($Lane.legacy_process_markers)
    }
  )
}

function Test-WdCliUpdateDeferred {
  param([ValidateSet('all', 'codex', 'claude', 'grok')] [string] $Provider = 'all')
  # Shared CLI installation paths must not change beneath either fleet lanes
  # or unrelated operator sessions. Update once on a genuinely cold start.
  # Get-AllProcessSnapshots is deliberately limited to PowerShell wrappers;
  # query native processes independently, including those with no command line.
  return @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
    [string]$_.Name -imatch '^(codex|claude|grok)\.exe$' -and
      ($Provider -ceq 'all' -or [string]$_.Name -ieq ($Provider + '.exe'))
  }).Count -gt 0
}

function Get-WdCliUpdateStatus {
  param([ValidateSet('codex', 'claude', 'grok')] [string] $Provider, [switch] $Skip)
  if ($Skip) { return 'operator_skipped' }
  if (Test-WdCliUpdateDeferred -Provider $Provider) { return 'deferred_live_sessions' }
  return 'pending'
}

function Invoke-WdGrokCliUpdate {
  param([Parameter(Mandatory)] [string] $Wrapper, [switch] $Skip)
  $updateStatus = Get-WdCliUpdateStatus -Provider grok -Skip:$Skip
  if ($updateStatus -cne 'pending') {
    return [pscustomobject]@{
      schema = 'wd.grok-cli-update.v1'; update_status = $updateStatus
      update_command = 'grok update'; before = $null; after = $null
    }
  }
  # Use this launcher's verified package, never the inherited session's older
  # pins. The helper holds Grok's existing OS lock across the update and probes
  # and refuses an unresolved attempt. This is not a model consultation.
  $global:LASTEXITCODE = 1
  $output = @(& $Wrapper -Tool 'tools/wd_grok_helper.py' -VerifyPackage --update-cli)
  $updateExitCode = $global:LASTEXITCODE
  $outputText = $output -join [Environment]::NewLine
  # The failure stays an exception here; error_kind and exit_code ride along
  # so the cold-start caller can record why without parsing the message.
  if ($updateExitCode -ne 0) {
    $failure = [InvalidOperationException]::new(
      ("grok update failed or blocked (exit {0}): {1}" -f $updateExitCode, $outputText))
    $failure.Data['error_kind'] = 'update_failed_or_blocked'
    $failure.Data['exit_code'] = [int]$updateExitCode
    throw $failure
  }
  $report = $null
  if (-not [string]::IsNullOrWhiteSpace($outputText)) {
    try {
      $report = $outputText | ConvertFrom-Json -ErrorAction Stop
    } catch [ArgumentException] {
      $report = $null
    }
  }
  if (
    $report -isnot [System.Management.Automation.PSCustomObject] -or
    -not $report.PSObject.Properties['schema'] -or
    -not $report.PSObject.Properties['update_status'] -or
    [string]$report.schema -cne 'wd.grok-cli-update.v1' -or
    [string]$report.update_status -cne 'updated'
  ) {
    $failure = [InvalidOperationException]::new('grok update returned no successful update receipt')
    $failure.Data['error_kind'] = 'invalid_receipt'
    $failure.Data['exit_code'] = 0
    throw $failure
  }
  return $report
}

function Invoke-WdGrokCliUpdateOptional {
  param([Parameter(Mandatory)] [string] $Wrapper, [switch] $Skip)
  # Grok is an optional advisory helper, so an ordinary Grok update failure is
  # recorded and shown and the native lanes still launch. Codex and Claude
  # update failures still abort the cold start. Cancellation is never turned
  # into a continued launch, and the helper's single-flight and unresolved
  # attempt refusals are reported, never bypassed.
  try {
    return Invoke-WdGrokCliUpdate -Wrapper $Wrapper -Skip:$Skip
  } catch [System.Management.Automation.PipelineStoppedException] {
    throw
  } catch [OperationCanceledException] {
    throw
  } catch {
    $exception = $_.Exception
    # Only the outcomes Invoke-WdGrokCliUpdate itself classified from the helper's reply (a refused or
    # failed update, an invalid receipt) are optional. A throw from the pinned wrapper - deployment
    # manifest, external anchor, package integrity or pin refusal from -VerifyPackage, the cold start's
    # only full package check - or any other unclassified error stays fatal (RCO1 cold-start F1).
    if (-not $exception.Data.Contains('error_kind') -or
        [string]$exception.Data['error_kind'] -cnotin @('update_failed_or_blocked', 'invalid_receipt')) {
      throw
    }
    $errorKind = [string]$exception.Data['error_kind']
    $exitCode = $exception.Data['exit_code']
    $errorText = ([string]$exception.Message -replace '\s+', ' ').Trim()
    if ($errorText.Length -gt 480) {
      $errorText = $errorText.Substring(0, 480)
    }
    # Explicit Continue: an inherited WarningPreference of Stop must not turn
    # this optional-failure notice into an abort (RCO2 W1).
    Write-Warning -WarningAction Continue (
      "grok update: failed ({0}); Grok stays optional and the native lanes still launch: {1}" -f
      $errorKind, $errorText)
    return [pscustomobject]@{
      schema = 'wd.grok-cli-update.v1'; update_status = 'failed'
      update_command = 'grok update'; before = $null; after = $null
      error_kind = $errorKind; exit_code = $exitCode; error = $errorText
    }
  }
}

function Invoke-WdGrokModelResolutionOptional {
  param(
    [Parameter(Mandatory)] [string] $Resolver,
    [Parameter(Mandatory)] [string] $OutputDirectory,
    [string] $GuidePath,
    [switch] $DryRun
  )
  # A missing or failing Grok CLI, or no verified live or cached model, leaves
  # Grok unavailable and visible; the native lanes still launch. The resolver
  # itself refuses to guess a model, and so does this wrapper: status is
  # verified only for the resolver's own verified record. Cancellation stops
  # the caller.
  $reason = $null
  $record = $null
  try {
    $records = @(
      @(& $Resolver -DryRun:$DryRun -OutputDirectory $OutputDirectory) | Where-Object {
        $_ -is [psobject] -and $_.PSObject.Properties['Model']
      }
    )
    if ($records.Count -eq 0) {
      $reason = 'the Grok model resolver returned no verified model record'
    } else {
      $record = $records[-1]
    }
  } catch [System.Management.Automation.PipelineStoppedException] {
    throw
  } catch [OperationCanceledException] {
    throw
  } catch {
    $reason = ([string]$_.Exception.Message -replace '\s+', ' ').Trim()
  }
  if ($null -ne $record -and $GuidePath -and -not (
      (Test-Path -LiteralPath $GuidePath -PathType Leaf) -and
      (Get-Item -LiteralPath $GuidePath).Length -gt 0)) {
    $record = $null
    $reason = 'the generated Grok model guide is missing or empty: ' + $GuidePath
  }
  if ($null -eq $record) {
    if ($reason.Length -gt 480) {
      $reason = $reason.Substring(0, 480)
    }
    # Explicit Continue, as above: a Stop preference must not abort on this notice.
    Write-Warning -WarningAction Continue (
      "Grok model: unavailable; Grok stays optional and the native lanes still launch: {0}" -f $reason)
    return [pscustomobject]@{
      schema = 'wd.grok-model-resolution.v1'; status = 'unavailable'
      model = $null; resolver_status = $null; error = $reason
    }
  }
  return [pscustomobject]@{
    schema = 'wd.grok-model-resolution.v1'; status = 'verified'
    model = [string]$record.Model
    resolver_status = $(if ($record.PSObject.Properties['Status']) { [string]$record.Status } else { $null })
    error = $null
  }
}

function Test-WdProcessIdentitySetExact {
  param(
    [AllowEmptyCollection()] [object[]] $Expected,
    [AllowEmptyCollection()] [object[]] $Actual
  )

  $expectedKeys = @(
    @($Expected) |
      ForEach-Object {
        '{0}|{1}|{2}' -f
          [int]$_.ProcessId,
          [string]$_.CreationDate,
          [string]$_.CommandLine
      } |
      Sort-Object
  )
  $actualKeys = @(
    @($Actual) |
      ForEach-Object {
        '{0}|{1}|{2}' -f
          [int]$_.ProcessId,
          [string]$_.CreationDate,
          [string]$_.CommandLine
      } |
      Sort-Object
  )
  if ($expectedKeys.Count -ne $actualKeys.Count) { return $false }
  for ($index = 0; $index -lt $expectedKeys.Count; $index++) {
    if ([string]$expectedKeys[$index] -cne [string]$actualKeys[$index]) {
      return $false
    }
  }
  return $true
}

function Resolve-LanePinState {
  param(
    [Parameter(Mandatory)] $Lane,
    [Parameter(Mandatory)] [string] $PrimaryRepoRoot,
    [Parameter(Mandatory)] [string] $ActualBranch,
    [Parameter(Mandatory)] [string] $ActualHead,
    [ValidateRange(0, 1)] [int] $LiveCount,
    [bool] $LiveGenerationAttested = $false
  )

  $branchExact = $ActualBranch -ceq [string]$Lane.branch
  $headExact = $ActualHead -ceq [string]$Lane.head
  $resumePolicy = [string]$Lane.resume_policy
  if ($resumePolicy -cnotin @('pinned', 'current_worktree')) {
    throw "lane '$($Lane.agent)' has unsupported resume_policy '$resumePolicy'"
  }
  if ([string]::IsNullOrWhiteSpace($ActualBranch)) {
    throw "lane '$($Lane.agent)' cannot resume a detached HEAD"
  }
  if ($ActualHead -cnotmatch '^[0-9a-f]{40}$') {
    throw "lane '$($Lane.agent)' resolved a malformed HEAD: $ActualHead"
  }
  if ($LiveCount -eq 1 -and -not $LiveGenerationAttested) {
    throw (
      "lane '$($Lane.agent)' has an unattested live generation; " +
      'external cold replacement is required before fleet mutation'
    )
  }
  if ($branchExact -and $headExact) {
    return [pscustomobject]@{
      exact = $true
      summary = 'branch/head exact'
    }
  }
  $allowCurrentWorktree = (
    $resumePolicy -ceq 'current_worktree' -and
    ($LiveCount -eq 0 -or ($LiveCount -eq 1 -and $LiveGenerationAttested))
  )
  if ($allowCurrentWorktree) {
    return [pscustomobject]@{
      exact = $false
      summary = if ($LiveCount -eq 0) {
        'cold resume from canonical current worktree'
      } else {
        'attested live process; current worktree drift accepted without relaunch'
      }
    }
  }
  if (-not $branchExact) {
    throw (
      "lane '$($Lane.agent)' branch mismatch: expected '$($Lane.branch)', " +
      "found '$ActualBranch'"
    )
  }
  throw (
    "lane '$($Lane.agent)' HEAD mismatch: expected '$($Lane.head)', " +
    "found '$ActualHead'"
  )
}

function Get-NamedCommandLineArgumentValue {
  param(
    [AllowEmptyString()] [string] $CommandLine,
    [Parameter(Mandatory)] [string] $Name
  )

  if ([string]::IsNullOrWhiteSpace($CommandLine)) {
    return ''
  }
  $pattern = '(?i)(?:^|\s)-{0}\s+(?:"(?<quoted>[^"]+)"|(?<plain>\S+))' -f
    [regex]::Escape($Name)
  $match = [regex]::Match($CommandLine, $pattern)
  if (-not $match.Success) {
    return ''
  }
  if ($match.Groups['quoted'].Success) {
    return [string]$match.Groups['quoted'].Value
  }
  return [string]$match.Groups['plain'].Value
}

function Resolve-WdLiveLaneManifest {
  param([string] $CommandLine, [string] $BundleStore)
  $explicit = Get-NamedCommandLineArgumentValue -CommandLine $CommandLine -Name 'ManifestPath'
  if ($explicit) { return (Resolve-NormalizedPath -Path $explicit) }
  # Stable wrappers supply ManifestPath inside PowerShell, not on the process
  # command line. Resolve their original immutable bundle by the command's
  # deployment hash, never by the mutable CURRENT deployment pointer.
  $anchor = Get-NamedCommandLineArgumentValue -CommandLine $CommandLine -Name 'ExpectedManifestHash'
  if ($anchor -cnotmatch '^[0-9A-Fa-f]{64}$') { throw 'Live wrapper has no deployment anchor' }
  [void](Assert-WdFleetPathWithoutReparse -Path $BundleStore -TrustedRoot $BundleStore -ExpectedType Directory)
  $bundleCandidates = @()
  foreach ($directory in @(Get-ChildItem -LiteralPath $BundleStore -Directory)) {
    if ($directory.Name -cnotmatch '^[0-9a-f]{40}$') { continue }
    $deployment = Join-Path $directory.FullName 'deployment-manifest.json'
    if (-not (Test-Path -LiteralPath $deployment -PathType Leaf)) { continue }
    [void](Assert-WdFleetPathWithoutReparse -Path $deployment -TrustedRoot $BundleStore -ExpectedType Leaf)
    if ((Get-FileHash -LiteralPath $deployment -Algorithm SHA256).Hash -ceq $anchor.ToUpperInvariant()) {
      $bundleCandidates += Join-Path $directory.FullName 'wd-fleet.json'
    }
  }
  if ($bundleCandidates.Count -ne 1) { throw 'Live wrapper deployment anchor does not identify exactly one installed bundle' }
  return $bundleCandidates[0]
}

function Test-WdLaneStartupModelSelection {
  param($Handshake, $Lane)
  $selection = if ([string]$Lane.model -ceq 'native') { 'native_resume_or_default' } else { 'explicit' }
  return ([string]$Handshake.model -ceq [string]$Lane.model -and
    [string]$Handshake.effort -ceq [string]$Lane.effort -and
    [string]$Handshake.model_selection -ceq $selection)
}

function Test-LaneGenerationAttestation {
  param(
    [Parameter(Mandatory)] $Lane,
    [Parameter(Mandatory)] $Process,
    [Parameter(Mandatory)] [string] $BundleStore,
    [Parameter(Mandatory)] [string] $MachineLauncher,
    [Parameter(Mandatory)] [string] $HandshakeRoot
  )

  try {
    if ([string]$Process.Name -cnotmatch '^(?i:powershell|pwsh)\.exe$') {
      return $false
    }
    $commandLine = [string]$Process.CommandLine
    $launcher = Resolve-NormalizedPath -Path (
      Get-NamedCommandLineArgumentValue -CommandLine $commandLine -Name 'File'
    )
    $manifestArgument = Resolve-WdLiveLaneManifest -CommandLine $commandLine -BundleStore $BundleStore
    $bundleRoot = if ($launcher.Equals(
        $MachineLauncher,
        [System.StringComparison]::OrdinalIgnoreCase
      )) {
      Resolve-NormalizedPath -Path (Split-Path -Parent $manifestArgument)
    } else {
      Resolve-NormalizedPath -Path (Split-Path -Parent $launcher)
    }
    if (
      [IO.Path]::GetFileName($launcher) -cne 'start-wd-agent.ps1' -or
      -not (Split-Path -Parent $bundleRoot).Equals(
        $BundleStore,
        [System.StringComparison]::OrdinalIgnoreCase
      ) -or
      [IO.Path]::GetFileName($bundleRoot) -cnotmatch '^[0-9a-f]{40}$'
    ) {
      return $false
    }
    $bundleCommit = [IO.Path]::GetFileName($bundleRoot)
    $agentLauncherPath = Join-Path $bundleRoot 'start-wd-agent.ps1'
    $fleetPath = Join-Path $bundleRoot 'wd-fleet.json'
    $deploymentPath = Join-Path $bundleRoot 'deployment-manifest.json'
    [void](Assert-WdFleetPathWithoutReparse `
      -Path $bundleRoot `
      -TrustedRoot $BundleStore `
      -ExpectedType Directory)
    foreach ($authorityPath in @(
        $agentLauncherPath,
        $fleetPath,
        $deploymentPath
      )) {
      [void](Assert-WdFleetPathWithoutReparse `
        -Path $authorityPath `
        -TrustedRoot $BundleStore `
        -ExpectedType Leaf)
    }
    if (
      -not $manifestArgument.Equals(
        (Resolve-NormalizedPath -Path $fleetPath),
        [System.StringComparison]::OrdinalIgnoreCase
      ) -or
      -not (Test-NamedCommandLineArgument `
        -CommandLine $commandLine `
        -Name 'Agent' `
        -Value ([string]$Lane.agent))
    ) {
      return $false
    }

    $deploymentSnapshot = Read-Utf8FleetSnapshot -Path $deploymentPath
    $deployment = [string]$deploymentSnapshot.Text |
      ConvertFrom-Json -ErrorAction Stop
    if (
      [int]$deployment.schema_version -ne 1 -or
      [string]$deployment.source_commit -cne $bundleCommit
    ) {
      return $false
    }
    foreach ($name in @('start-wd-agent.ps1', 'wd-fleet.json')) {
      $expectedHash = [string]$deployment.files.PSObject.Properties[$name].Value
      $path = if ($name -ceq 'start-wd-agent.ps1') {
        $agentLauncherPath
      } else {
        $fleetPath
      }
      if (
        [string]::IsNullOrWhiteSpace($expectedHash) -or
        -not (Test-Path -LiteralPath $path -PathType Leaf) -or
        (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -cne $expectedHash
      ) {
        return $false
      }
    }
    $launcherText = Get-Content `
      -LiteralPath $agentLauncherPath `
      -Raw `
      -ErrorAction Stop
    if ($launcherText.IndexOf(
        'ExpectedManifestHash',
        [System.StringComparison]::Ordinal
      ) -ge 0) {
      $commandAnchor = Get-NamedCommandLineArgumentValue `
        -CommandLine $commandLine `
        -Name 'ExpectedManifestHash'
      if (
        $commandAnchor -cnotmatch '^[0-9A-Fa-f]{64}$' -or
        [string]$deploymentSnapshot.Hash -cne
          $commandAnchor.ToUpperInvariant()
      ) {
        return $false
      }
    }
    $liveFleetSnapshot = Read-Utf8FleetSnapshot -Path $fleetPath
    $expectedLiveFleetHash = [string](
      $deployment.files.PSObject.Properties['wd-fleet.json'].Value
    )
    if ([string]$liveFleetSnapshot.Hash -cne $expectedLiveFleetHash) {
      return $false
    }
    $liveManifest = [string]$liveFleetSnapshot.Text |
      ConvertFrom-Json -ErrorAction Stop
    $liveLane = @(
      @($liveManifest.lanes) |
        Where-Object { [string]$_.agent -ceq [string]$Lane.agent }
    )
    if ($liveLane.Count -ne 1) {
      return $false
    }
    $liveLane = $liveLane[0]
    if (
      [string]$liveLane.agent_uuid -cne [string]$Lane.agent_uuid -or
      [string]$liveLane.role -cne [string]$Lane.role -or
      [string]$liveLane.branch -cne [string]$Lane.branch -or
      [string]$liveLane.head -cne [string]$Lane.head -or
      -not ([string]$liveLane.worktree).Equals(
        [string]$Lane.worktree,
        [System.StringComparison]::OrdinalIgnoreCase
      )
    ) {
      return $false
    }

    $runId = Get-NamedCommandLineArgumentValue `
      -CommandLine $commandLine `
      -Name 'RunId'
    $handshakeArgument = Get-NamedCommandLineArgumentValue `
      -CommandLine $commandLine -Name 'HandshakeDirectory'
    if (-not $handshakeArgument -and $runId -cmatch '^[a-zA-Z0-9_-]+$') {
      # start-wd-agent supports this default for a direct single-lane resume.
      # Verify the same confined path rather than rejecting a valid live lane.
      $handshakeArgument = Join-Path $HandshakeRoot $runId
    }
    $handshakeDirectory = Resolve-NormalizedPath -Path $handshakeArgument
    if (
      [string]::IsNullOrWhiteSpace($runId) -or
      -not (Split-Path -Parent $handshakeDirectory).Equals(
        $HandshakeRoot,
        [System.StringComparison]::OrdinalIgnoreCase
      ) -or
      [IO.Path]::GetFileName($handshakeDirectory) -cne $runId
    ) {
      return $false
    }
    $handshakePath = Join-Path $handshakeDirectory (
      '{0}.json' -f [string]$Lane.agent
    )
    $handshake = (Read-NonEmptyFile `
      -Path $handshakePath `
      -Label 'live lane handshake') | ConvertFrom-Json -ErrorAction Stop
    $expectedCliExecutable = Resolve-ApplicationPath -Name ([string]$Lane.cli)
    $expectedCliHash = (
      Get-FileHash -LiteralPath $expectedCliExecutable -Algorithm SHA256
    ).Hash
    if (
      [int]$handshake.schema_version -ne 1 -or
      [string]$handshake.status -cne 'bridge_bootstrapped' -or
      [int]$handshake.pid -ne [int]$Process.ProcessId -or
      [string]$handshake.agent -cne [string]$Lane.agent -or
      [string]$handshake.agent_uuid -cne [string]$Lane.agent_uuid -or
      [string]$handshake.role -cne [string]$Lane.role -or
      [string]$handshake.run_id -cne $runId -or
      [string]$handshake.baseline_branch -cne [string]$Lane.branch -or
      [string]$handshake.baseline_head -cne [string]$Lane.head -or
      [string]$handshake.resume_policy -cne [string]$Lane.resume_policy -or
      # A live process is attested against its own hash-verified generation.
      # New startup preferences do not invalidate an unchanged running session.
      -not (Test-WdLaneStartupModelSelection -Handshake $handshake -Lane $liveLane) -or
      -not ([string]$handshake.cli_executable).Equals(
        $expectedCliExecutable,
        [System.StringComparison]::OrdinalIgnoreCase
      ) -or
      [string]$handshake.cli_executable_sha256 -cne $expectedCliHash -or
      -not (Test-WdJsonBooleanTrue -Object $handshake -Name 'append_canary') -or
      [string]$handshake.append_canary_task_id -cne
        "wd-append-canary-$runId" -or
      -not (Test-WdJsonIntegerRange `
        -Object $handshake `
        -Name 'append_canary_latency_ms' `
        -Minimum 0 `
        -Maximum 5000) -or
      [string]$handshake.bundle_generation -cne $bundleCommit -or
      [string]$handshake.branch -cnotmatch '^\S+$' -or
      [string]$handshake.head -cnotmatch '^[0-9a-f]{40}$' -or
      -not (Test-WdJsonBooleanTrue `
        -Object $handshake `
        -Name 'target_state_manifested') -or
      [string]$handshake.target_state_id -cne 'wd-swarm-target-state-v1' -or
      [string]$handshake.target_state_image_sha256 -cne
        [string]$targetState.image_sha256 -or
      [string]$handshake.target_state_image_delivery -cne $(
        if ([string]$Lane.cli -ceq 'codex.cmd') {
          'codex_cli_initial_image'
        } else {
          'claude_initial_read_visual'
        }
      ) -or
      -not (Test-WdJsonBooleanTrue `
        -Object $handshake `
        -Name 'target_state_image_initial_turn_only') -or
      -not ([string]$handshake.worktree).Equals(
        [string]$Lane.worktree,
        [System.StringComparison]::OrdinalIgnoreCase
      )
    ) {
      return $false
    }
    $processCreated = ConvertTo-UtcDateTimeOffset `
      -Value $Process.CreationDate `
      -Label 'live lane process creation'
    $handshakeCreated = ConvertTo-UtcDateTimeOffset `
      -Value $handshake.created_at_utc `
      -Label 'live lane handshake creation'
    $canaryCreated = ConvertTo-UtcDateTimeOffset `
      -Value $handshake.append_canary_event_utc `
      -Label 'live lane append canary creation'
    $ageAtHandshake = $handshakeCreated - $processCreated
    $ageAtCanary = $canaryCreated - $processCreated
    if ([string]$Lane.agent -ceq 'codex-lead-1' -and [string]$Lane.turn_mode -ceq 'interactive') {
      $readyPath=Join-Path ([string]$Lane.worktree) '.codex-audit/wd-turn-loop/native-terminal.json'
      [void](Assert-WdFleetPathWithoutReparse -Path $readyPath -TrustedRoot ([IO.Path]::GetPathRoot($readyPath)) -ExpectedType Leaf)
      $ready=(Read-NonEmptyFile -Path $readyPath -Label 'native Lead queue readiness') | ConvertFrom-Json
      if ($ready.schema -cne 'wd.native-lead-ready.v1' -or $ready.agent -cne 'codex-lead-1' -or
          $ready.status -cne 'terminal_ready' -or $ready.bridge_wake_transport -cne 'codex_queue' -or
          $ready.generation -cne $bundleCommit -or $ready.session_id -cne $runId -or
          [int]$ready.relay_pid -ne [int]$Process.ProcessId -or
          $ready.thread_id -cnotmatch '^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$' -or
          -not ([string]$ready.worktree).Equals([string]$Lane.worktree,[StringComparison]::OrdinalIgnoreCase)) { return $false }
      $native=@(Get-CimInstance Win32_Process -Filter ("ProcessId=" + [int]$ready.native_pid) -ErrorAction Stop)
      if ($native.Count -ne 1 -or $native[0].Name -ine 'codex.exe' -or
          [int]$native[0].ParentProcessId -ne [int]$Process.ProcessId -or
          [string]$native[0].CommandLine -notmatch ('\bresume\s+"?' + [regex]::Escape($ready.thread_id) + '"?(?:\s|$)')) { return $false }
      $nativeCreated=ConvertTo-UtcDateTimeOffset -Value $native[0].CreationDate -Label 'native Lead process'
      $readyNativeCreated=ConvertTo-UtcDateTimeOffset -Value $ready.native_process_start_utc -Label 'native Lead readiness'
      $readyRelayCreated=ConvertTo-UtcDateTimeOffset -Value $ready.relay_process_start_utc -Label 'Lead relay readiness'
      if ([Math]::Abs(($readyNativeCreated-$nativeCreated).TotalSeconds) -ge 1 -or
          [Math]::Abs(($readyRelayCreated-$processCreated).TotalSeconds) -ge 1) { return $false }
    }
    return (
      $ageAtHandshake.TotalSeconds -ge 0 -and
      $ageAtHandshake.TotalMinutes -le 5 -and
      $ageAtCanary.TotalSeconds -ge -5 -and
      $ageAtCanary.TotalMinutes -le 5 -and
      $canaryCreated -le $handshakeCreated
    )
  } catch {
    return $false
  }
}

function Test-ToolsProcessReadiness {
  param(
    [Parameter(Mandatory)] $Process,
    [Parameter(Mandatory)] $ToolsConfig,
    [Parameter(Mandatory)] [string] $Generation
  )

  try {
    $readinessPath = Resolve-NormalizedPath -Path (
      [string]$ToolsConfig.readiness_path
    )
    if (-not (Test-Path -LiteralPath $readinessPath -PathType Leaf)) {
      return $false
    }
    $record = (Get-Content -LiteralPath $readinessPath -Raw) |
      ConvertFrom-Json -ErrorAction Stop
    $surfaceProperty = $ToolsConfig.PSObject.Properties['conversation_surface']
    $surface = if ($null -eq $surfaceProperty) { 'none' } else { [string]$surfaceProperty.Value }
    if ($surface -cnotin @('none', 'local_window', 'native_terminal')) { return $false }
    $expectedSchema = if ($surface -ceq 'native_terminal') { 'wd.tools-consumer-ready.v3' } elseif ($surface -ceq 'local_window') {
      'wd.tools-consumer-ready.v2'
    } else { 'wd.tools-consumer-ready.v1' }
    $expectedCodex = Resolve-ApplicationPath -Name 'codex.cmd'
    $expectedCodexHash = (
      Get-FileHash -LiteralPath $expectedCodex -Algorithm SHA256
    ).Hash
    $expectedPython = Resolve-NormalizedPath -Path (
      [string]$ToolsConfig.python_executable
    )
    [void](Assert-WdFleetPathWithoutReparse `
        -Path $expectedPython `
        -TrustedRoot ([IO.Path]::GetPathRoot($expectedPython)) `
        -ExpectedType Leaf)
    $expectedPythonHash = (
      Get-FileHash -LiteralPath $expectedPython -Algorithm SHA256
    ).Hash
    $resumeCurrent = [string]$ToolsConfig.resume_policy -ceq 'current_worktree'
    $pinValid = if ($resumeCurrent) {
      [string]$record.branch -cmatch '^\S+$' -and
      [string]$record.head -cmatch '^[0-9a-f]{40}$' -and
      [string]$record.baseline_branch -ceq [string]$ToolsConfig.branch -and
      [string]$record.baseline_head -ceq [string]$ToolsConfig.head
    } else {
      [string]$record.branch -ceq [string]$ToolsConfig.branch -and
      [string]$record.head -ceq [string]$ToolsConfig.head
    }
    if (
      [string]$record.schema -cne $expectedSchema -or
      [string]$record.generation -cne $Generation -or
      [int]$record.pid -ne [int]$Process.ProcessId -or
      -not $pinValid -or
      [string]$record.resume_policy -cne [string]$ToolsConfig.resume_policy -or
      [string]$record.model -cne [string]$ToolsConfig.model -or
      [string]$record.reasoning_effort -cne [string]$ToolsConfig.reasoning_effort -or
      -not ([string]$record.codex_command).Equals(
        $expectedCodex,
        [System.StringComparison]::OrdinalIgnoreCase
      ) -or
      [string]$record.codex_command_sha256 -cne $expectedCodexHash -or
      -not ([string]$record.python_executable).Equals(
        $expectedPython,
        [System.StringComparison]::OrdinalIgnoreCase
      ) -or
      [string]$record.python_executable_sha256 -cne $expectedPythonHash -or
      -not (Test-WdJsonBooleanTrue `
        -Object $record `
        -Name 'target_state_manifested') -or
      [string]$record.target_state_image_sha256 -cne
        [string]$targetState.image_sha256 -or
      [string]$record.target_state_image_delivery -cne
        'codex_cli_initial_image' -or
      -not (Test-WdJsonBooleanTrue `
        -Object $record `
        -Name 'target_state_image_initial_tick_only') -or
      [string]$record.run_id -cnotmatch '^[A-Za-z0-9._-]{1,128}$' -or
      [string]$record.session_id -cne [string]$record.run_id -or
      -not (Test-WdJsonBooleanTrue -Object $record -Name 'append_canary') -or
      [string]$record.append_canary_task_id -cne
        "wd-append-canary-$([string]$record.run_id)" -or
      -not (Test-WdJsonIntegerRange `
        -Object $record `
        -Name 'append_canary_latency_ms' `
        -Minimum 0 `
        -Maximum 5000) -or
      [string]$record.target_state_id -cne 'wd-swarm-target-state-v1' -or
      -not ([string]$record.config_path).Equals(
        [string]$ToolsConfig.config_path,
        [System.StringComparison]::OrdinalIgnoreCase
      ) -or
      -not ([string]$record.worktree).Equals(
        [string]$ToolsConfig.worktree,
        [System.StringComparison]::OrdinalIgnoreCase
      )
    ) {
      return $false
    }
    $processCreated = ConvertTo-UtcDateTimeOffset `
      -Value $Process.CreationDate `
      -Label 'Tools process creation'
    $recordCreated = ConvertTo-UtcDateTimeOffset `
      -Value $record.process_start_utc `
      -Label 'Tools readiness process creation'
    $readyAt = ConvertTo-UtcDateTimeOffset `
      -Value $record.ready_at_utc `
      -Label 'Tools readiness creation'
    $canaryAt = ConvertTo-UtcDateTimeOffset `
      -Value $record.append_canary_event_utc `
      -Label 'Tools append canary creation'
    if ($surface -ceq 'native_terminal') {
      if ($record.status -cne 'terminal_ready' -or $record.readiness_scope -cne 'native_cli_only' -or
          $record.conversation_surface -cne 'native_terminal' -or $record.agent -cne 'codex-tools-1' -or
          $record.task_completion_verified -isnot [bool] -or $record.task_completion_verified -or
          [string]$record.thread_id -cnotmatch '^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$') { return $false }
      $nativeMatches = @(Get-CimInstance Win32_Process | Where-Object { [int]$_.ProcessId -eq [int]$record.native_pid })
      if ($nativeMatches.Count -ne 1) { return $false }
      $native = $nativeMatches[0]
      $nativeAt = ConvertTo-UtcDateTimeOffset -Value $native.CreationDate -Label 'Tools native creation'
      $recordedNativeAt = ConvertTo-UtcDateTimeOffset -Value $record.native_process_start_utc -Label 'Tools native recorded creation'
      if ([int]$native.ParentProcessId -ne [int]$Process.ProcessId -or
          [int]$record.native_parent_pid -ne [int]$Process.ProcessId -or $native.Name -ine 'codex.exe' -or
          -not ([string]$native.ExecutablePath).Equals($expectedCodex,[StringComparison]::OrdinalIgnoreCase) -or
          $nativeAt -lt $recordCreated -or $nativeAt -gt $readyAt -or
          [Math]::Abs(($nativeAt - $recordedNativeAt).TotalSeconds) -gt 1) { return $false }
    }
    if ($surface -ceq 'local_window') {
      if ([string]$record.status -cne 'transport_ready' -or
          [string]$record.conversation_surface -cne 'local_window' -or
          [string]$record.readiness_scope -cne 'ui_transport_only' -or
          -not (Test-WdJsonBooleanTrue -Object $record -Name 'transport_ready') -or
          $record.native_checkpoint_verified -isnot [bool] -or
          $record.task_completion_verified -isnot [bool] -or $record.task_completion_verified -or
          [string]::IsNullOrWhiteSpace([string]$record.thread_id) -or
          [string]$record.thread_id -cnotmatch '^[A-Za-z0-9._-]{1,128}$' -or
          -not (Test-WdJsonIntegerRange -Object $record -Name 'native_pid' -Minimum 1 -Maximum ([int]::MaxValue)) -or
          -not (Test-WdJsonIntegerRange -Object $record -Name 'native_parent_pid' -Minimum 1 -Maximum ([int]::MaxValue)) -or
          [int]$record.native_parent_pid -ne [int]$Process.ProcessId) { return $false }
      $transportAt = ConvertTo-UtcDateTimeOffset -Value $record.transport_ready_at_utc -Label 'Tools transport readiness'
      $nativeAt = ConvertTo-UtcDateTimeOffset -Value $record.native_process_start_utc -Label 'Tools native creation'
      if ($transportAt -ne $readyAt -or $readyAt -gt [DateTimeOffset]::UtcNow.AddSeconds(5) -or
          $nativeAt -lt $recordCreated -or $nativeAt -gt $transportAt) { return $false }
      $nativeProcesses = @(Get-CimInstance -ClassName Win32_Process `
        -Filter ("ProcessId={0}" -f [int]$record.native_pid) -ErrorAction Stop)
      if ($nativeProcesses.Count -ne 1) { return $false }
      $native = $nativeProcesses[0]
      $observedNativeAt = ConvertTo-UtcDateTimeOffset -Value $native.CreationDate -Label 'observed Tools native creation'
      if ([int]$native.ProcessId -ne [int]$record.native_pid -or
          [int]$native.ParentProcessId -ne [int]$Process.ProcessId -or
          [string]$native.Name -ine 'codex.exe' -or
          -not ([string]$native.ExecutablePath).Equals($expectedCodex, [StringComparison]::OrdinalIgnoreCase) -or
          [Math]::Abs(($observedNativeAt - $nativeAt).TotalSeconds) -gt 1) { return $false }
      # Transport attestation prevents duplicate ownership; it is never a
      # substitute for native checkpoint or task/release acceptance evidence.
    }
    return (
      [Math]::Abs(($recordCreated - $processCreated).TotalSeconds) -le 1 -and
      $readyAt -ge $recordCreated -and
      $canaryAt -ge $recordCreated.AddSeconds(-5) -and
      $canaryAt -le $readyAt
    )
  } catch {
    return $false
  }
}

function Write-ToolsReadinessWarning {
  param([Parameter(Mandatory)] $ToolsConfig)

  $readinessPath = Resolve-NormalizedPath -Path (
    [string]$ToolsConfig.readiness_path
  )
  $record = (Read-NonEmptyFile `
    -Path $readinessPath `
    -Label 'Tools readiness record') |
    ConvertFrom-Json -ErrorAction Stop
  if ([string]$record.schema -ceq 'wd.tools-consumer-ready.v3') {
    Write-Host 'codex-tools-1 is open in the standard Codex terminal. Bridge wake notifications are delivered through codex queue to this conversation, including while idle or minimized. Verify task progress in the terminal and bridge evidence.'
    return
  }
  if ([string]$record.schema -ceq 'wd.tools-consumer-ready.v2') {
    Write-Host ('codex-tools-1 conversation transport is live; latest native checkpoint verified: ' +
      [string]$record.native_checkpoint_verified + '. Transport is not task completion.')
    return
  }
  if ([string]$record.status -ceq 'degraded') {
    Write-Warning (
      'codex-tools-1 is headless and live, but its initial Codex tick was ' +
      "degraded: disposition=$([string]$record.initial_tick_disposition) " +
      "exit_code=$([string]$record.initial_tick_exit_code) " +
      "timed_out=$([string]$record.initial_tick_timed_out) " +
      "log=$([string]$record.initial_tick_log_path)"
    )
  }
}

function Get-ToolsProcessState {
  param(
    [Parameter(Mandatory)] $ToolsConfig,
    [Parameter(Mandatory)] [string] $Generation,
    [Parameter(Mandatory)] [object[]] $Processes,
    [string] $BundleLauncherScript = ''
  )
  $launcherScripts = @(
    Resolve-NormalizedPath -Path ([string]$ToolsConfig.launcher_script)
  )
  if (-not [string]::IsNullOrWhiteSpace($BundleLauncherScript)) {
    $bundleLauncher = Resolve-NormalizedPath -Path $BundleLauncherScript
    if ($bundleLauncher -notin $launcherScripts) {
      $launcherScripts += $bundleLauncher
    }
  }
  $configPath = Resolve-NormalizedPath -Path ([string]$ToolsConfig.config_path)
  $generation = $Generation.ToLowerInvariant()
  if ($Generation -cne $generation -or $generation -cnotmatch '^[0-9a-f]{40}$') {
    throw 'Tools process generation must be a full lowercase Git commit'
  }
  $agentPattern = '(?i)(?:^|\s)-Agent\s+["'']?' +
    [regex]::Escape([string]$ToolsConfig.agent) + '(?:["'']?)(?:\s|$)'
  $wrappers = @(
    $Processes | Where-Object {
      $commandLine = [string]$_.CommandLine
      [string]$_.Name -match '^(?i:powershell|pwsh)\.exe$' -and
      @($launcherScripts | Where-Object {
          Test-NamedCommandLineArgument `
            -CommandLine $commandLine `
            -Name 'File' `
            -Value $_
        }).Count -eq 1
    }
  )
  $generationWrappers = @(
    $wrappers | Where-Object {
      $commandLine = [string]$_.CommandLine
      (Test-NamedCommandLineArgument `
        -CommandLine $commandLine `
        -Name 'ConfigPath' `
        -Value $configPath) -and
      (Test-NamedCommandLineArgument `
        -CommandLine $commandLine `
        -Name 'Generation' `
        -Value $generation)
    }
  )
  $current = @(
    $generationWrappers | Where-Object {
      Test-ToolsProcessReadiness `
        -Process $_ `
        -ToolsConfig $ToolsConfig `
        -Generation $generation
    }
  )
  $currentIds = @($current | ForEach-Object { [int]$_.ProcessId })
  $starting = @(
    $generationWrappers |
      Where-Object { [int]$_.ProcessId -notin $currentIds }
  )
  $generationIds = @(
    $generationWrappers | ForEach-Object { [int]$_.ProcessId }
  )
  $stale = @(
    $wrappers | Where-Object { [int]$_.ProcessId -notin $generationIds }
  )
  $legacy = @(
    $Processes | Where-Object {
      $commandLine = [string]$_.CommandLine
      $commandLine.IndexOf(
        'Start-AgentBridgeConsumerLoop.ps1',
        [System.StringComparison]::OrdinalIgnoreCase
      ) -ge 0 -and
      $commandLine -match $agentPattern
    }
  )
  return [pscustomobject]@{
    current = @($current)
    starting = @($starting)
    stale = @($stale)
    legacy = @($legacy)
  }
}

function Wait-WdToolsCurrentProcess {
  [CmdletBinding()]
  param(
    [Parameter(Mandatory)] $ToolsConfig,
    [Parameter(Mandatory)] [string] $Generation,
    [Parameter(Mandatory)] [int] $TimeoutSeconds,
    [string] $BundleLauncherScript = '',
    [scriptblock] $ProcessSnapshotAction = { Get-AllProcessSnapshots },
    [int] $PollMilliseconds = 500,
    [int] $ProgressSeconds = 30
  )

  if ($TimeoutSeconds -lt 0) {
    throw 'Tools readiness timeout cannot be negative'
  }
  if ($PollMilliseconds -lt 0) {
    throw 'Tools readiness poll interval cannot be negative'
  }
  if ($ProgressSeconds -lt 1) {
    throw 'Tools readiness progress interval must be positive'
  }

  $startedAt = Get-Date
  $deadline = $startedAt.AddSeconds($TimeoutSeconds)
  $nextProgressAt = $startedAt.AddSeconds($ProgressSeconds)
  do {
    $processes = @(& $ProcessSnapshotAction)
    $state = Get-ToolsProcessState `
      -ToolsConfig $ToolsConfig `
      -Generation $Generation `
      -Processes $processes `
      -BundleLauncherScript $BundleLauncherScript
    $current = @($state.current)
    $starting = @($state.starting)
    $stale = @($state.stale)
    $legacy = @($state.legacy)
    if (
      $current.Count -eq 1 -and
      $starting.Count -eq 0 -and
      $stale.Count -eq 0 -and
      $legacy.Count -eq 0
    ) {
      return $state
    }
    if ((Get-Date) -ge $deadline) {
      break
    }
    $now = Get-Date
    if ($now -ge $nextProgressAt) {
      $readyState = if (Test-Path `
          -LiteralPath ([string]$ToolsConfig.readiness_path) `
          -PathType Leaf) {
        'present-but-not-yet-attested'
      } else {
        'pending-initial-tick'
      }
      $progressMessage = ((
        '  Tools readiness progress: elapsed={0}s; ' +
        'current/starting/stale/legacy={1}/{2}/{3}/{4}; record={5}; ' +
        'timeout={6}s'
      ) -f
          [int][Math]::Floor(($now - $startedAt).TotalSeconds),
          $current.Count,
          $starting.Count,
          $stale.Count,
          $legacy.Count,
          $readyState,
          $TimeoutSeconds
      )
      Write-Host $progressMessage
      $nextProgressAt = $now.AddSeconds($ProgressSeconds)
    }
    if ($PollMilliseconds -gt 0) {
      Start-Sleep -Milliseconds $PollMilliseconds
    }
  } while ($true)

  throw (
    'Tools supervisor did not establish exactly one current-generation ' +
    "consumer; current/starting/stale/legacy=$($current.Count)/" +
    "$($starting.Count)/$($stale.Count)/$($legacy.Count)"
  )
}

function Assert-DeployedBundle {
  param([Parameter(Mandatory)] $Manifest)

  $deploymentManifestPath = Join-Path $PSScriptRoot (
    [string]$Manifest.deployment.manifest_file
  )
  if (-not (Test-Path -LiteralPath $deploymentManifestPath -PathType Leaf)) {
    $insideSource = $false
    try {
      $insideSource = (
        Invoke-CheckedGit -Worktree $PSScriptRoot -Arguments @(
          'rev-parse',
          '--is-inside-work-tree'
        )
      ) -eq 'true'
    } catch {
      $insideSource = $false
    }
    if (-not $insideSource) {
      throw "deployed reboot bundle has no deployment manifest: $deploymentManifestPath"
    }
    $sourceCommonGit = Resolve-NormalizedPath -Path (
      Invoke-CheckedGit -Worktree $PSScriptRoot -Arguments @(
        'rev-parse',
        '--path-format=absolute',
        '--git-common-dir'
      )
    )
    $expectedSourceCommonGit = Resolve-NormalizedPath -Path (
      [string]$Manifest.repo_common_git_dir
    )
    if (-not $sourceCommonGit.Equals(
        $expectedSourceCommonGit,
        [System.StringComparison]::OrdinalIgnoreCase
      )) {
      throw 'source-tree reboot rehearsal is not inside canonical C:\Python\project2'
    }
    Write-Host '  bundle: source-tree mode (deployment manifest not required)'
    return 'source'
  }
  $expectedManifestHash = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
  $deploymentSnapshot = Read-Utf8FleetSnapshot -Path $deploymentManifestPath
  if (
    $expectedManifestHash -cnotmatch '^[0-9A-Fa-f]{64}$' -or
    [string]$deploymentSnapshot.Hash -cne
      $expectedManifestHash.ToUpperInvariant()
  ) {
    throw 'deployed reboot manifest is not externally anchored'
  }

  $deployment = [string]$deploymentSnapshot.Text |
    ConvertFrom-Json -ErrorAction Stop
  if ([int]$deployment.schema_version -ne 1) {
    throw "unsupported deployment manifest schema: $($deployment.schema_version)"
  }
  $fileProperties = @($deployment.files.PSObject.Properties)
  if ($fileProperties.Count -eq 0) {
    throw "deployment manifest has no file hashes: $deploymentManifestPath"
  }

  $listed = @{}
  foreach ($property in $fileProperties) {
    $relativeName = [string]$property.Name
    if (
      [System.IO.Path]::IsPathRooted($relativeName) -or
      $relativeName -match '(^|[\\/])\.\.([\\/]|$)'
    ) {
      throw "deployment manifest contains unsafe relative path: $relativeName"
    }
    $candidate = Resolve-NormalizedPath -Path (Join-Path $PSScriptRoot $relativeName)
    $bundleRoot = Resolve-NormalizedPath -Path $PSScriptRoot
    if (-not (
        $candidate.Equals($bundleRoot, [System.StringComparison]::OrdinalIgnoreCase) -or
        $candidate.StartsWith(
          ($bundleRoot + '\'),
          [System.StringComparison]::OrdinalIgnoreCase
        )
      )) {
      throw "deployment manifest path escapes the bundle: $relativeName"
    }
    # Packages include empty Python initializers and binary dependencies.
    # The externally anchored byte hash, not decoded text, verifies content.
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
      throw "deployed bundle file is missing: $candidate"
    }
    $expectedHash = ([string]$property.Value).ToUpperInvariant()
    $actualHash = (Get-FileHash -LiteralPath $candidate -Algorithm SHA256).Hash.ToUpperInvariant()
    if ($expectedHash -cne $actualHash) {
      throw "deployed bundle hash mismatch: $relativeName"
    }
    $listed[$relativeName.ToLowerInvariant()] = $true
  }
  foreach ($requiredName in @($Manifest.deployment.required_bundle_files)) {
    if (-not $listed.ContainsKey(([string]$requiredName).ToLowerInvariant())) {
      throw "deployment manifest does not cover required file: $requiredName"
    }
  }
  if (
    (Get-FileHash -LiteralPath $deploymentManifestPath -Algorithm SHA256).Hash -cne
      $expectedManifestHash.ToUpperInvariant()
  ) {
    throw 'deployed reboot manifest changed during bundle verification'
  }
  Write-Host ("  bundle: verified {0} deployed file hash(es)" -f $fileProperties.Count)
  return 'deployed'
}

if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
  throw "fleet manifest is missing: $ManifestPath"
}
$manifestSnapshot = Read-Utf8FleetSnapshot -Path $ManifestPath
$fixedDeploymentManifest = Join-Path $PSScriptRoot 'deployment-manifest.json'
if (Test-Path -LiteralPath $fixedDeploymentManifest -PathType Leaf) {
  $bundledFleetPath = Resolve-NormalizedPath -Path (
    Join-Path $PSScriptRoot 'wd-fleet.json'
  )
  if (-not (Resolve-NormalizedPath -Path $ManifestPath).Equals(
      $bundledFleetPath,
      [System.StringComparison]::OrdinalIgnoreCase
    )) {
    throw 'deployed fleet launcher requires its bundled wd-fleet.json'
  }
  $expectedManifestHash = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
  $deploymentAnchorSnapshot = Read-Utf8FleetSnapshot `
    -Path $fixedDeploymentManifest
  if (
    $expectedManifestHash -cnotmatch '^[0-9A-Fa-f]{64}$' -or
    [string]$deploymentAnchorSnapshot.Hash -cne
      $expectedManifestHash.ToUpperInvariant()
  ) {
    throw 'fleet deployment manifest is not externally anchored'
  }
  $bundleManifestAnchor = $expectedManifestHash.ToUpperInvariant()
  $deploymentAnchor = [string]$deploymentAnchorSnapshot.Text |
    ConvertFrom-Json -ErrorAction Stop
  $fleetHashProperty = $deploymentAnchor.files.PSObject.Properties['wd-fleet.json']
  if (
    $null -eq $fleetHashProperty -or
    [string]$manifestSnapshot.Hash -cne [string]$fleetHashProperty.Value
  ) {
    throw 'loaded fleet manifest does not match the externally anchored bundle'
  }
}
$manifest = [string]$manifestSnapshot.Text |
  ConvertFrom-Json -ErrorAction Stop
if ([int]$manifest.schema_version -ne 2) {
  throw "unsupported fleet manifest schema: $($manifest.schema_version)"
}
$gitProperty = $manifest.PSObject.Properties['git_executable']
if (
  $null -eq $gitProperty -or
  [string]::IsNullOrWhiteSpace([string]$gitProperty.Value)
) {
  throw 'fleet manifest is missing git_executable'
}
$script:WdGitExecutable = Resolve-WdFleetGitApplication `
  -ConfiguredPath ([string]$gitProperty.Value)
$targetState = $manifest.target_state
if (
  $null -eq $targetState -or
  [string]$targetState.id -cne 'wd-swarm-target-state-v1' -or
  [string]$targetState.capability_effect -cne 'none' -or
  [string]$targetState.relative_path -cne 'WD_SWARM_TARGET_STATE_V1.md' -or
  [string]$targetState.sha256 -cnotmatch '^[0-9A-F]{64}$' -or
  [string]$targetState.image_relative_path -cne 'WaggleDanceSwarmAi.png' -or
  [string]$targetState.image_sha256 -cnotmatch '^[0-9A-F]{64}$' -or
  [string]$targetState.image_sha256 -cne
    [string]$targetState.source_image_sha256 -or
  [string]$targetState.presentation -cne
    'multimodal_initial_turn_once_per_lane_session'
) {
  throw 'fleet target-state manifest is missing or unsafe'
}
$targetStatePath = Join-Path $PSScriptRoot ([string]$targetState.relative_path)
[void](Assert-WdFleetPathWithoutReparse `
  -Path $targetStatePath `
  -TrustedRoot $PSScriptRoot `
  -ExpectedType Leaf)
[void](Read-NonEmptyFile -Path $targetStatePath -Label 'fleet target state')
if (
  (Get-FileHash -LiteralPath $targetStatePath -Algorithm SHA256).Hash -cne
    [string]$targetState.sha256
) {
  throw 'fleet target-state document hash mismatch'
}
$targetImagePath = Join-Path $PSScriptRoot (
  [string]$targetState.image_relative_path
)
[void](Assert-WdFleetPathWithoutReparse `
  -Path $targetImagePath `
  -TrustedRoot $PSScriptRoot `
  -ExpectedType Leaf)
if (
  (Get-FileHash -LiteralPath $targetImagePath -Algorithm SHA256).Hash -cne
    [string]$targetState.image_sha256
) {
  throw 'fleet target-state image hash mismatch'
}
$targetImageLength = (Get-Item -LiteralPath $targetImagePath -Force).Length
if ($targetImageLength -lt 1 -or $targetImageLength -gt 10MB) {
  throw 'fleet target-state image size is unsafe'
}
$parallelPolicy = $manifest.parallel_policy
if (
  $null -eq $parallelPolicy -or
  [string]$parallelPolicy.id -cne 'wd-swarm-parallel-policy-v1' -or
  [string]$parallelPolicy.capability_effect -cne 'none' -or
  [string]$parallelPolicy.relative_path -cne 'WD_SWARM_PARALLEL_POLICY_V1.md' -or
  [string]$parallelPolicy.sha256 -cnotmatch '^[0-9A-F]{64}$'
) {
  throw 'fleet parallel-policy manifest is missing or unsafe'
}
$parallelPolicyPath = Join-Path $PSScriptRoot (
  [string]$parallelPolicy.relative_path
)
[void](Read-NonEmptyFile -Path $parallelPolicyPath -Label 'fleet parallel policy')
if (
  (Get-FileHash -LiteralPath $parallelPolicyPath -Algorithm SHA256).Hash -cne
    [string]$parallelPolicy.sha256
) {
  throw 'fleet parallel-policy document hash mismatch'
}
if (@($manifest.lanes).Count -ne 4) {
  throw "fleet manifest must pin exactly four windowed lanes"
}

Write-Host ''
Write-Host '=== WaggleDance reboot preflight ===' -ForegroundColor Cyan
$bundleMode = Assert-DeployedBundle -Manifest $manifest
Assert-WdLauncherBundleMode `
  -BundleMode $bundleMode `
  -LauncherMode $launcherMode
$bundleGeneration = if ($bundleMode -ceq 'deployed') {
  [string]$deploymentAnchor.source_commit
} else {
  Invoke-CheckedGit -Worktree $PSScriptRoot -Arguments @('rev-parse', 'HEAD')
}
$bundleGeneration = $bundleGeneration.ToLowerInvariant()
if ($bundleGeneration -cnotmatch '^[0-9a-f]{40}$') {
  throw 'reboot bundle generation must be a full lowercase Git commit'
}
if (
  $bundleMode -ceq 'deployed' -and
  [IO.Path]::GetFileName(
    (Resolve-NormalizedPath -Path $PSScriptRoot)
  ) -cne $bundleGeneration
) {
  throw 'deployed reboot bundle directory does not match its source commit'
}

[void](Read-NonEmptyFile -Path ([string]$manifest.state_precedence.roles) -Label 'fleet roles')
[void](Read-NonEmptyFile -Path ([string]$manifest.state_precedence.current_handoff) -Label 'current restart handoff')
$currentPointer = [string]$manifest.state_precedence.current_state_pointer
if (
  $DryRun -and
  $bundleMode -ceq 'source' -and
  -not (Test-Path -LiteralPath $currentPointer -PathType Leaf)
) {
  Write-Warning "DryRun: current reboot pointer will be generated during committed bundle deployment: $currentPointer"
} else {
  [void](Read-NonEmptyFile -Path $currentPointer -Label 'current reboot pointer')
}

$resolver = Join-Path $PSScriptRoot 'Resolve-WdGrokModel.ps1'
$taskConsoleContainment = Join-Path $PSScriptRoot 'Set-WdTaskConsoleContainment.ps1'
$scheduledTaskRegistration = Join-Path $PSScriptRoot 'Register-WdScheduledTasks.ps1'
$agentLauncherTarget = Join-Path $PSScriptRoot 'start-wd-agent.ps1'
$machineRoot = Split-Path -Parent (Resolve-NormalizedPath -Path $currentPointer)
$agentLauncher = Join-Path $machineRoot 'start-wd-agent.ps1'
$laneAttestationPaths = @{
  BundleStore = if ($bundleMode -ceq 'deployed') {
    Split-Path -Parent (Resolve-NormalizedPath -Path $PSScriptRoot)
  } else {
    # A source-tree DryRun is not inside an installed bundle.
    'C:\Python\wd-reboot-bundles'
  }
  MachineLauncher = $agentLauncher
  HandshakeRoot = Resolve-NormalizedPath -Path ([string]$manifest.handshake_root)
}
$promptWatcherScript = Join-Path $PSScriptRoot 'Watch-CodexPrompts.ps1'
$promptWatcherTargetTitle = 'codex-lead-1'
$promptWatcherWindowTitle = 'WD-Codex-Prompt-Watcher'
$promptWatcherRecoveryRoot = Split-Path -Parent ([string]$manifest.handshake_root)
$promptWatcherLogDirectory = Join-Path $promptWatcherRecoveryRoot 'prompt-watchers'
$promptWatcherLogPath = Join-Path $promptWatcherLogDirectory 'codex-lead-1.log'
[void](Read-NonEmptyFile -Path $resolver -Label 'Grok model resolver')
[void](Read-NonEmptyFile -Path $taskConsoleContainment -Label 'scheduled-task console containment')
[void](Read-NonEmptyFile -Path $scheduledTaskRegistration -Label 'supervisor task registration')
[void](Read-NonEmptyFile -Path $agentLauncherTarget -Label 'per-lane launcher target')
[void](Read-NonEmptyFile -Path $promptWatcherScript -Label 'Codex Lead prompt watcher')
if ($promptWatcherWindowTitle.IndexOf(
    $promptWatcherTargetTitle,
    [StringComparison]::OrdinalIgnoreCase
  ) -ge 0) {
  throw 'Codex prompt-watcher window title must not contain its target title'
}
if ($promptWatcherWindowTitle -cnotmatch '^[A-Za-z0-9._-]+$') {
  throw 'Codex prompt-watcher window title is not native-argument safe'
}
if ($bundleMode -ceq 'deployed') {
  [void](Read-NonEmptyFile `
    -Path $agentLauncher `
    -Label 'stable per-lane forwarding launcher')
} elseif (-not (Test-Path -LiteralPath $agentLauncher -PathType Leaf)) {
  Write-Warning (
    "DryRun: stable per-lane launcher will be installed at $agentLauncher"
  )
}

$expectedCommonGit = Resolve-NormalizedPath -Path ([string]$manifest.repo_common_git_dir)
$processes = Get-AllProcessSnapshots
$codexUpdateStatus = Get-WdCliUpdateStatus -Provider codex -Skip:$SkipCliUpdate
$claudeUpdateStatus = Get-WdCliUpdateStatus -Provider claude -Skip:$SkipCliUpdate
$grokUpdateStatus = Get-WdCliUpdateStatus -Provider grok -Skip:$SkipCliUpdate
$laneStates = @()
$expectedLaneRuntimes = @{
  'codex-lead-1' = [pscustomobject]@{ cli = 'codex.cmd' }
  'claude-rco-1' = [pscustomobject]@{ cli = 'claude.cmd' }
  'claude-rco-2' = [pscustomobject]@{ cli = 'claude.cmd' }
  'claude-rco-3' = [pscustomobject]@{ cli = 'claude.cmd' }
  'fable-5' = [pscustomobject]@{ cli = 'claude.cmd' }
}
foreach ($lane in @($manifest.lanes)) {
  $laneTurnMode = 'interactive'
  if ($lane.PSObject.Properties.Name -contains 'turn_mode') {
    $laneTurnMode = [string]$lane.turn_mode
  }
  if ($laneTurnMode -cnotin @('interactive', 'managed')) {
    throw "lane '$($lane.agent)' has an unsupported turn mode"
  }
  $expectedRuntime = $expectedLaneRuntimes[[string]$lane.agent]
  if (
    $null -eq $expectedRuntime -or
    [string]$lane.cli -cne [string]$expectedRuntime.cli -or
    [string]$lane.model -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}$' -or
    [string]$lane.effort -cnotin @('native','low','medium','high','xhigh','max','ultra') -or
    (([string]$lane.model -ceq 'native') -ne ([string]$lane.effort -ceq 'native')) -or
    ([string]$lane.model -ceq 'native' -and $laneTurnMode -cne 'interactive')
  ) {
    throw "lane '$($lane.agent)' runtime selection differs from the supported fleet contract"
  }
  $worktree = Resolve-NormalizedPath -Path ([string]$lane.worktree)
  $dedicatedProperty = $lane.PSObject.Properties['require_dedicated_worktree']
  if ($null -eq $dedicatedProperty -or $dedicatedProperty.Value -isnot [bool]) {
    throw "lane '$($lane.agent)' is missing boolean require_dedicated_worktree"
  }
  if (-not $worktree.StartsWith('C:\', [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "lane '$($lane.agent)' worktree is not on persistent C: drive: $worktree"
  }
  if (-not (Test-Path -LiteralPath $worktree -PathType Container)) {
    throw "lane '$($lane.agent)' worktree is missing: $worktree"
  }
  $actualTop = Resolve-NormalizedPath -Path (
    Invoke-CheckedGit -Worktree $worktree -Arguments @('rev-parse', '--show-toplevel')
  )
  $actualCommon = Resolve-NormalizedPath -Path (
    Invoke-CheckedGit -Worktree $worktree -Arguments @(
      'rev-parse',
      '--path-format=absolute',
      '--git-common-dir'
    )
  )
  $actualBranch = Invoke-CheckedGit -Worktree $worktree -Arguments @('branch', '--show-current')
  $actualHead = Invoke-CheckedGit -Worktree $worktree -Arguments @('rev-parse', 'HEAD')
  if (-not $actualTop.Equals($worktree, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "lane '$($lane.agent)' has unexpected Git top-level: $actualTop"
  }
  if (-not $actualCommon.Equals($expectedCommonGit, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "lane '$($lane.agent)' is not a canonical project2 worktree"
  }
  $live = @(Get-LaneProcesses -Lane $lane -Processes $processes -AllowUnpinnedParser:($bundleMode -ceq 'source' -and $DryRun))
  if ($live.Count -gt 1) {
    throw "duplicate live lane '$($lane.agent)' PID(s): $(@($live.ProcessId) -join ',')"
  }
  $liveGenerationAttested = (
    $live.Count -eq 1 -and
    (Test-LaneGenerationAttestation -Lane $lane -Process $live[0] @laneAttestationPaths)
  )
  $pinLiveCount = if ($bundleMode -ceq 'source' -and $DryRun) {
    # A source rehearsal cannot launch a duplicate. Model the next cold boot
    # from the canonical current worktree even when the already-live process
    # belongs to the previously deployed handshake schema.
    0
  } else {
    $live.Count
  }
  $pinState = Resolve-LanePinState `
    -Lane $lane `
    -PrimaryRepoRoot ([string]$manifest.primary_repo_root) `
    -ActualBranch $actualBranch `
    -ActualHead $actualHead `
    -LiveCount $pinLiveCount `
    -LiveGenerationAttested:$liveGenerationAttested
  if ($bundleMode -ceq 'deployed' -and $laneTurnMode -ceq 'managed' -and $live.Count -eq 0) {
    # Reuse the lane launcher's read-only native occupancy guard before any
    # Apply mutation. It rechecks again at actual launch; this is not a lease
    # reservation or proof of a completed model turn.
    $admission = & $agentLauncherTarget -Agent ([string]$lane.agent) `
      -DryRun -CheckManagedAdmission -ExpectedManifestHash $bundleManifestAnchor `
      -ExternalSessionsPath $ExternalSessionsPath -ExternalSessionsHash $ExternalSessionsHash
    if ($null -eq $admission -or -not [bool]$admission.dry_run -or
        [string]$admission.turn_mode -cne 'managed') {
      throw "managed admission preflight did not return a valid result for $($lane.agent)"
    }
  }
  if ($bundleMode -ceq 'deployed' -and $laneTurnMode -ceq 'interactive' -and $live.Count -eq 0) {
    # Resolve saved provider conversations before updates, scheduler changes or
    # opening any terminals. Broken history must not become a partial restore.
    $resumePlan = & $agentLauncherTarget -Agent ([string]$lane.agent) -DryRun `
      -ExpectedManifestHash $bundleManifestAnchor `
      -ExternalSessionsPath $ExternalSessionsPath -ExternalSessionsHash $ExternalSessionsHash
    if ($null -eq $resumePlan -or -not [bool]$resumePlan.dry_run -or
        [string]$resumePlan.agent -cne [string]$lane.agent) {
      throw "conversation resume preflight did not return a valid result for $($lane.agent)"
    }
  }
  if (-not [bool]$pinState.exact) {
    Write-Warning (
      "lane '$($lane.agent)' uses resume_policy=current_worktree and has moved from baseline " +
      "$($lane.branch)@$($lane.head) to $actualBranch@$actualHead"
    )
  }
  $trustedSessionStarter = if ($bundleMode -ceq 'deployed') {
    Join-Path $PSScriptRoot (
      'tools-bootstrap\.agent-bridge\bin\Start-AgentBridgeSession.ps1'
    )
  } else {
    Join-Path (
      Resolve-NormalizedPath -Path (Join-Path $PSScriptRoot '..\..\..')
    ) '.agent-bridge\bin\Start-AgentBridgeSession.ps1'
  }
  [void](Read-NonEmptyFile `
    -Path $trustedSessionStarter `
    -Label "lane '$($lane.agent)' trusted bridge starter")
  [void](Read-NonEmptyFile -Path ([string]$lane.prompt) -Label "lane '$($lane.agent)' role prompt")
  [void](Read-NonEmptyFile -Path ([string]$lane.handoff) -Label "lane '$($lane.agent)' handoff")

  $laneStates += [pscustomobject]@{
    lane = $lane
    live = $live
    pin_state = $pinState
    native_lead = ($lane.agent -ceq 'codex-lead-1' -and $laneTurnMode -ceq 'interactive' -and
      (!$lane.PSObject.Properties['conversation_surface'] -or $lane.conversation_surface -ceq 'none'))
    actual_branch = $actualBranch
    actual_head = $actualHead
  }
  Write-Host (
    "  lane {0}: {1}; live launchers={2}" -f
      $lane.agent,
      [string]$pinState.summary,
      $live.Count
  )
}

$codexPath = Resolve-ApplicationPath -Name 'codex.cmd'
$claudePath = Resolve-ApplicationPath -Name 'claude.cmd'
$codexUpdatePath = Resolve-WdNpmUpdateShim -Name 'codex.cmd'
$claudeUpdatePath = Resolve-WdNpmUpdateShim -Name 'claude.cmd'
$wtPath = Resolve-ApplicationPath -Name 'wt.exe'
$codexHash = (Get-FileHash -LiteralPath $codexPath -Algorithm SHA256).Hash
$claudeHash = (Get-FileHash -LiteralPath $claudePath -Algorithm SHA256).Hash
$codexUpdateHash = (Get-FileHash -LiteralPath $codexUpdatePath -Algorithm SHA256).Hash
$claudeUpdateHash = (Get-FileHash -LiteralPath $claudeUpdatePath -Algorithm SHA256).Hash
Write-Host '  Codex version probe:'
$codexVersion = Invoke-CheckedNative -Path $codexPath -Arguments @('--version') -Label 'codex version probe'
Write-Host '  Codex update command probe:'
[void](Invoke-CheckedNative -Path $codexUpdatePath -Arguments @('update', '--help') -Label 'codex update help')
Write-Host '  Claude Code version probe:'
$claudeVersion = Invoke-CheckedNative -Path $claudePath -Arguments @('--version') -Label 'claude version probe'
Write-Host '  Claude Code update command probe:'
[void](Invoke-CheckedNative -Path $claudeUpdatePath -Arguments @('update', '--help') -Label 'claude update help')

$containment = $manifest.merge_driver_containment
$standingTask = Get-ScheduledTask `
  -TaskName ([string]$containment.standing_task) `
  -TaskPath '\' `
  -ErrorAction Stop
if ([bool]$standingTask.Settings.Enabled -ne [bool]$containment.required_enabled) {
  throw "merge-driver containment violated: '$($containment.standing_task)' enabled=$($standingTask.Settings.Enabled)"
}
if ([string]$standingTask.State -cne [string]$containment.required_state) {
  throw "merge-driver containment violated: expected state '$($containment.required_state)', found '$($standingTask.State)'"
}
$liveApplyDrivers = @(
  $processes | Where-Object {
    $commandLine = [string]$_.CommandLine
    $commandLine.IndexOf(
      'Invoke-BridgeMergeDriver.ps1',
      [System.StringComparison]::OrdinalIgnoreCase
    ) -ge 0 -and
    (Test-ContainsApplySwitch $commandLine)
  }
)
if ($liveApplyDrivers.Count -gt 0) {
  throw "merge-driver containment violated: live Apply PID(s) $(@($liveApplyDrivers.ProcessId) -join ',')"
}

$legacyTask = Get-OptionalScheduledTask -TaskName ([string]$containment.legacy_task)
if ($legacyTask -and [bool]$legacyTask.Settings.Enabled) {
  foreach ($action in @($legacyTask.Actions)) {
    if (-not (Test-DirectLegacyDriverAction `
        -Execute ([string]$action.Execute) `
        -Arguments ([string]$action.Arguments) `
        -ExpectedScript ([string]$containment.legacy_script)
      )) {
      throw "legacy merge-driver task is enabled without a proven non-Apply action"
    }
  }
}

$toolsConfig = $manifest.tools_supervisor
$bundleToolsConfig = Join-Path $PSScriptRoot 'wd_supervisor_loop.json'
$bundleToolsLauncher = Join-Path $PSScriptRoot 'start-wd-tools-consumer.ps1'
[void](Read-NonEmptyFile -Path $bundleToolsConfig -Label 'bundled Tools consumer config')
$bundledTools = (Get-Content -LiteralPath $bundleToolsConfig -Raw | ConvertFrom-Json -ErrorAction Stop).tools_consumer
$fleetSurfaceProperty = $toolsConfig.PSObject.Properties['conversation_surface']
$bundleSurfaceProperty = $bundledTools.PSObject.Properties['conversation_surface']
$fleetToolsSurface = if ($null -eq $fleetSurfaceProperty) { 'none' } else { [string]$fleetSurfaceProperty.Value }
$bundleToolsSurface = if ($null -eq $bundleSurfaceProperty) { 'none' } else { [string]$bundleSurfaceProperty.Value }
if ($fleetToolsSurface -cnotin @('none', 'local_window', 'native_terminal') -or $fleetToolsSurface -cne $bundleToolsSurface) {
  throw 'Tools conversation surface differs between fleet and supervisor config'
}
[void](Read-NonEmptyFile -Path $bundleToolsLauncher -Label 'bundled Tools consumer launcher')
$supervisorTask = Get-WdSingleScheduledTask `
  -TaskName ([string]$toolsConfig.task_name)
[void](Read-NonEmptyFile -Path ([string]$toolsConfig.supervisor_script) -Label 'Tools supervisor wrapper')
$expectedSupervisorWorkingDirectory = [IO.Path]::GetDirectoryName(
  [string]$toolsConfig.supervisor_script
)
$expectedSupervisorExecutable = [IO.Path]::Combine(
  [Environment]::SystemDirectory,
  'WindowsPowerShell',
  'v1.0',
  'powershell.exe'
)
$expectedSupervisorArguments = (
  '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass ' +
  '-File "{0}" -Apply' -f [string]$toolsConfig.supervisor_script
)
$legacySupervisorArguments = (
  '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass ' +
  '-File "{0}" -Apply' -f [string]$toolsConfig.supervisor_script
)
if (@($supervisorTask.Triggers).Count -ne 1) {
  throw 'Tools supervisor must have exactly one trigger'
}
$expectedSupervisorPrincipalSid = [string](
  [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
)
$expectedSupervisorStartBoundary = [string]$supervisorTask.Triggers[0].StartBoundary
$supervisorEnvelopeIsHidden = Test-WdSupervisorTaskEnvelopeExact `
  -Task $supervisorTask `
  -ExpectedExecutable $expectedSupervisorExecutable `
  -ExpectedArguments $expectedSupervisorArguments `
  -ExpectedWorkingDirectory $expectedSupervisorWorkingDirectory `
  -ExpectedPrincipalSid $expectedSupervisorPrincipalSid `
  -ExpectedStartBoundary $expectedSupervisorStartBoundary
$supervisorEnvelopeIsLegacy = Test-WdSupervisorTaskEnvelopeExact `
  -Task $supervisorTask `
  -ExpectedExecutable $expectedSupervisorExecutable `
  -ExpectedArguments $legacySupervisorArguments `
  -ExpectedWorkingDirectory $expectedSupervisorWorkingDirectory `
  -ExpectedPrincipalSid $expectedSupervisorPrincipalSid `
  -ExpectedStartBoundary $expectedSupervisorStartBoundary
if (-not $supervisorEnvelopeIsHidden -and -not $supervisorEnvelopeIsLegacy) {
  throw 'Tools supervisor action is not the exact stable registered tuple'
}
$preflightSupervisorArguments = if ($supervisorEnvelopeIsHidden) {
  $expectedSupervisorArguments
} else {
  Write-Warning 'WD-Supervisor uses the verified legacy visible action; Apply will replace it with the hidden exact tuple before activation'
  $legacySupervisorArguments
}
$supervisorTaskActivation = Get-WdSupervisorTaskActivationPlan -Task $supervisorTask
if ($restoreSupervisorOff -and [bool]$supervisorTaskActivation.initially_enabled) {
  throw ('Supervisor OFF: WD-Supervisor is not exactly Disabled (state={0}); restore refused before any mutation and never disables it. Nothing was changed.' -f [string]$supervisorTask.State)
}
Write-Host ("  WD-Supervisor activation: {0}" -f $(if ($restoreSupervisorOff) {
  'Supervisor OFF: exactly Disabled; restore never registers, enables or starts it'
} else {
  [string]$supervisorTaskActivation.summary
}))

$leadPromptWatcherLane = @(
  $laneStates | Where-Object {
    [string]$_.lane.agent -ceq $promptWatcherTargetTitle -and
    [string]$_.lane.cli -ceq 'codex.cmd'
  }
)
if ($leadPromptWatcherLane.Count -ne 1) {
  throw 'Codex prompt watcher requires exactly one codex-lead-1 lane'
}
$promptWatcherState = Get-WdCodexPromptWatcherState `
  -Processes $processes `
  -WatcherScript $promptWatcherScript `
  -TargetTitle $promptWatcherTargetTitle `
  -LogPath $promptWatcherLogPath `
  -ExpectedExecutable $expectedSupervisorExecutable
$promptWatcherPolicy = Get-WdLeadPromptWatcherPolicy `
  -Lane $leadPromptWatcherLane[0].lane -WatcherState $promptWatcherState
$promptWatcherRequired = [bool]$promptWatcherPolicy.required
if ($promptWatcherRequired) {
  Write-Host (
  '  Codex Lead prompt watcher: {0}; DANGEROUS AllowAll, strict title={1}, log={2}' -f
    [string]$promptWatcherState.summary,
    $promptWatcherTargetTitle,
    $promptWatcherLogPath
  )
} else {
  Write-Host ("  Codex Lead prompt watcher: {0}" -f $promptWatcherPolicy.summary)
}

$toolsSnapshotPath = if ($bundleMode -ceq 'source') {
  $bundleToolsConfig
} else {
  [string]$toolsConfig.snapshot_path
}
[void](Read-NonEmptyFile -Path $toolsSnapshotPath -Label 'Tools supervisor snapshot')
$snapshot = (Get-Content -LiteralPath $toolsSnapshotPath -Raw) |
  ConvertFrom-Json -ErrorAction Stop
if ([string]$snapshot.schema -cne [string]$toolsConfig.snapshot_schema) {
  throw "Tools supervisor snapshot schema mismatch: $($snapshot.schema)"
}
$toolsSnapshot = $snapshot.tools_consumer
if (
  [string]$toolsSnapshot.agent -cne [string]$toolsConfig.agent -or
  [string]$toolsSnapshot.agent_uuid -cne [string]$toolsConfig.agent_uuid -or
  -not ([string]$toolsSnapshot.worktree).Equals(
    [string]$toolsConfig.worktree,
    [System.StringComparison]::OrdinalIgnoreCase
  )
) {
  throw 'Tools supervisor snapshot has the wrong agent, UUID, or worktree'
}
if (
  [string]$toolsSnapshot.expected_branch -cne [string]$toolsConfig.branch -or
  [string]$toolsSnapshot.expected_head -cne [string]$toolsConfig.head -or
  [string]$toolsSnapshot.resume_policy -cne [string]$toolsConfig.resume_policy -or
  [string]$toolsSnapshot.model -cne [string]$toolsConfig.model -or
  [string]$toolsSnapshot.reasoning_effort -cne [string]$toolsConfig.reasoning_effort -or
  -not ([string]$toolsSnapshot.python_executable).Equals(
    [string]$toolsConfig.python_executable,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  [bool]$toolsSnapshot.require_dedicated_worktree -ne
    [bool]$toolsConfig.require_dedicated_worktree -or
  -not ([string]$toolsSnapshot.primary_repo_root).Equals(
    [string]$manifest.primary_repo_root,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  -not ([string]$toolsSnapshot.expected_common_git_dir).Equals(
    [string]$manifest.repo_common_git_dir,
    [System.StringComparison]::OrdinalIgnoreCase
  )
) {
  throw 'Tools supervisor snapshot has inconsistent runtime identity pins'
}
if (-not ([string]$snapshot.watchers.git_executable).Equals(
    [string]$manifest.git_executable,
    [System.StringComparison]::OrdinalIgnoreCase
  )) {
  throw 'Tools supervisor snapshot has an inconsistent Git executable pin'
}
if ([bool]$toolsConfig.require_dedicated_worktree) {
  foreach ($lane in @($manifest.lanes)) {
    if ((Resolve-NormalizedPath -Path ([string]$lane.worktree)).Equals(
        (Resolve-NormalizedPath -Path ([string]$toolsConfig.worktree)),
        [System.StringComparison]::OrdinalIgnoreCase
      )) {
      throw "Tools worktree must be dedicated and not shared with lane '$($lane.agent)'"
    }
  }
}
if (
  [string]$toolsSnapshot.launcher_script -cne [string]$toolsConfig.launcher_script -or
  [string]$toolsSnapshot.config_path -cne [string]$toolsConfig.config_path -or
  -not ([string]$toolsSnapshot.readiness_path).Equals(
    [string]$toolsConfig.readiness_path,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  -not ([string]$toolsSnapshot.replacement_conflict_path).Equals(
    [string]$toolsConfig.replacement_conflict_path,
    [System.StringComparison]::OrdinalIgnoreCase
  )
) {
  throw (
    'Tools supervisor snapshot has an unexpected launcher, config, readiness, ' +
    'or replacement-conflict path'
  )
}
if ($toolsSnapshot.PSObject.Properties['executable']) {
  throw 'Tools supervisor snapshot must not pin an executable path'
}
if ($bundleMode -ceq 'deployed') {
  [void](Read-NonEmptyFile -Path ([string]$toolsConfig.launcher_script) -Label 'Tools consumer wrapper')
  [void](Read-NonEmptyFile -Path ([string]$toolsConfig.config_path) -Label 'Tools consumer config')
  if (
    (Get-FileHash -LiteralPath ([string]$toolsConfig.config_path) -Algorithm SHA256).Hash -cne
    (Get-FileHash -LiteralPath $bundleToolsConfig -Algorithm SHA256).Hash
  ) {
    throw 'Tools consumer config differs from the committed deployed bundle'
  }
} else {
  foreach ($machineFile in @(
      [pscustomobject]@{
        Path = [string]$toolsConfig.snapshot_path
        BundlePath = $bundleToolsConfig
        Label = 'snapshot'
      },
      [pscustomobject]@{
        Path = [string]$toolsConfig.config_path
        BundlePath = $bundleToolsConfig
        Label = 'config'
      }
    )) {
    if (-not (Test-Path -LiteralPath $machineFile.Path -PathType Leaf)) {
      Write-Warning (
        "DryRun: deployed Tools $($machineFile.Label) is missing; " +
        "the source bundle is being rehearsed: $($machineFile.Path)"
      )
      continue
    }
    if (
      (Get-FileHash -LiteralPath $machineFile.Path -Algorithm SHA256).Hash -cne
      (Get-FileHash -LiteralPath $machineFile.BundlePath -Algorithm SHA256).Hash
    ) {
      Write-Warning (
        "DryRun: deployed Tools $($machineFile.Label) differs from " +
        'the source bundle; deployment will replace it'
      )
    }
  }
  if (-not (Test-Path -LiteralPath ([string]$toolsConfig.launcher_script) -PathType Leaf)) {
    Write-Warning (
      'DryRun: deployed Tools forwarding launcher is missing; ' +
      "deployment will create it: $($toolsConfig.launcher_script)"
    )
  }
}
$toolsConflictPath = Resolve-NormalizedPath -Path (
  [string]$toolsConfig.replacement_conflict_path
)
if (Test-Path -LiteralPath $toolsConflictPath -PathType Leaf) {
  throw (
    'Tools replacement is blocked by a persistent orphan-conflict marker; ' +
    "inspect and clear it only after process cleanup: $toolsConflictPath"
  )
}
$toolsProcessState = Get-ToolsProcessState `
  -ToolsConfig $toolsConfig `
  -Generation $bundleGeneration `
  -Processes $processes `
  -BundleLauncherScript $bundleToolsLauncher
$toolsLive = @($toolsProcessState.current)
$toolsStarting = @($toolsProcessState.starting)
$toolsStale = @($toolsProcessState.stale)
$toolsLegacy = @($toolsProcessState.legacy)
if ($toolsLive.Count -gt 1) {
  throw "duplicate supervisor-managed Tools consumers PID(s): $(@($toolsLive | ForEach-Object { [string]$_.ProcessId }) -join ',')"
}
if ($toolsStarting.Count -gt 1) {
  throw "duplicate starting Tools consumers PID(s): $(@($toolsStarting | ForEach-Object { [string]$_.ProcessId }) -join ',')"
}
if ($toolsLegacy.Count -gt 0) {
  throw "legacy Tools consumers block safe restore PID(s): $(@($toolsLegacy | ForEach-Object { [string]$_.ProcessId }) -join ',')"
}
if (
  $toolsStale.Count -gt 1 -or
  ($toolsLive.Count -eq 1 -and (
      $toolsStarting.Count -gt 0 -or
      $toolsStale.Count -gt 0
    )) -or
  ($toolsStarting.Count -eq 1 -and $toolsStale.Count -gt 0)
) {
  throw (
    'conflicting Tools wrappers current/starting/stale PID(s): ' +
    "$(@($toolsLive | ForEach-Object { [string]$_.ProcessId }) -join ',') / " +
    "$(@($toolsStarting | ForEach-Object { [string]$_.ProcessId }) -join ',') / " +
    "$(@($toolsStale | ForEach-Object { [string]$_.ProcessId }) -join ',')"
  )
}
$toolsValidationLauncher = if ($bundleMode -ceq 'deployed') {
  [string]$toolsConfig.launcher_script
} else {
  $bundleToolsLauncher
}
$toolsValidationConfig = if ($bundleMode -ceq 'deployed') {
  [string]$toolsConfig.config_path
} else {
  $bundleToolsConfig
}
$toolsValidationOutput = @(
  & $toolsValidationLauncher `
    -ConfigPath $toolsValidationConfig `
    -Generation $bundleGeneration `
    -ValidateOnly
)
$toolsValidation = @(
  $toolsValidationOutput |
    Where-Object {
      $_ -is [psobject] -and
      [string]$_.schema -ceq 'wd.tools-consumer-validation.v1'
    }
)
if ($toolsValidation.Count -ne 1) {
  throw 'Tools consumer returned no exact validation record'
}
$toolsValidation = $toolsValidation[0]
$toolsValidationPinValid = if (
  [string]$toolsConfig.resume_policy -ceq 'current_worktree'
) {
  [string]$toolsValidation.branch -cmatch '^\S+$' -and
  [string]$toolsValidation.head -cmatch '^[0-9a-f]{40}$' -and
  [string]$toolsValidation.baseline_branch -ceq [string]$toolsConfig.branch -and
  [string]$toolsValidation.baseline_head -ceq [string]$toolsConfig.head
} else {
  [string]$toolsValidation.branch -ceq [string]$toolsConfig.branch -and
  [string]$toolsValidation.head -ceq [string]$toolsConfig.head
}
if (
  -not [bool]$toolsValidation.validated -or
  [string]$toolsValidation.generation -cne $bundleGeneration -or
  -not ([string]$toolsValidation.readiness_path).Equals(
    [string]$toolsConfig.readiness_path,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  -not ([string]$toolsValidation.worktree).Equals(
    [string]$toolsConfig.worktree,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  -not $toolsValidationPinValid -or
  [string]$toolsValidation.resume_policy -cne [string]$toolsConfig.resume_policy -or
  [string]$toolsValidation.model -cne [string]$toolsConfig.model -or
  [string]$toolsValidation.reasoning_effort -cne [string]$toolsConfig.reasoning_effort -or
  [string]$toolsValidation.target_state_id -cne [string]$targetState.id -or
  -not ([string]$toolsValidation.target_state_image_path).Equals(
    $targetImagePath,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  [string]$toolsValidation.target_state_image_sha256 -cne
    [string]$targetState.image_sha256 -or
  [string]$toolsValidation.target_state_image_delivery -cne
    'codex_cli_initial_image' -or
  -not [bool]$toolsValidation.target_state_image_initial_tick_only -or
  -not ([string]$toolsValidation.git_top).Equals(
    [string]$toolsConfig.worktree,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  -not ([string]$toolsValidation.primary_repo_root).Equals(
    [string]$manifest.primary_repo_root,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  -not ([string]$toolsValidation.common_git_dir).Equals(
    [string]$manifest.repo_common_git_dir,
    [System.StringComparison]::OrdinalIgnoreCase
  ) -or
  [bool]$toolsValidation.require_dedicated_worktree -ne
    [bool]$toolsConfig.require_dedicated_worktree
) {
  throw 'Tools consumer validation does not match fleet pins'
}
Write-Host (
  "  Tools consumer current/starting/stale count: {0}/{1}/{2}; supervisor and deliberate driver HOLD are exact" -f
    $toolsLive.Count,
    $toolsStarting.Count,
    $toolsStale.Count
)
Write-Host (
  "  Visual target: exact PNG will be delivered once in each lane's initial model turn; sha256={0}" -f
    [string]$targetState.image_sha256
)
if ($toolsLive.Count -eq 1) {
  Write-ToolsReadinessWarning -ToolsConfig $toolsConfig
}

Write-Host '  Grok model viability probe:'
if (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'deployment-manifest.json')) {
  Write-Host '  Passive Grok role, history and hourly-budget recovery:'
  & (Join-Path $PSScriptRoot 'Initialize-WdGrokRecovery.ps1') | Format-List | Out-Host
}
$grokPreflightRecord = Invoke-WdGrokModelResolutionOptional `
  -Resolver $resolver -OutputDirectory ([string]$manifest.grok_output_directory) -DryRun
if ($grokPreflightRecord.status -ceq 'verified') {
  Write-Host ("    model: {0}" -f $grokPreflightRecord.model)
} else {
  Write-Host '    model: unavailable (Grok is optional; the native lanes still launch)'
}

Write-Host '  Scheduled-task console/HOLD preflight:'
$taskConsolePreflight = @(& $taskConsoleContainment)
if ($taskConsolePreflight.Count -ne 1 -or
    [string]$taskConsolePreflight[0].schema -cne
      'wd.task-console-containment.v1') {
  throw 'scheduled-task console containment returned no exact preflight record'
}
$taskConsolePreflight[0] | Format-List | Out-Host

$supervisorPlan = Get-WdSupervisorInvocationPlan `
  -BundleMode $bundleMode `
  -SourceScript (Join-Path $PSScriptRoot 'wd_supervisor.ps1') `
  -SourceConfig $bundleToolsConfig `
  -DeployedScript ([string]$toolsConfig.supervisor_script)
$supervisorPreflightScript = [string]$supervisorPlan.preflight_script
$supervisorPreflightParameters = [hashtable]$supervisorPlan.preflight_parameters
Write-Host '  Supervisor byte-inert watcher/Tools preflight:'
$supervisorPreflightOutput = @(
  & $supervisorPreflightScript @supervisorPreflightParameters
)
if (@($supervisorPreflightOutput | Where-Object {
      [string]$_ -cmatch '(^|\s)CONFLICT(\s|$)'
    }).Count -gt 0) {
  throw 'supervisor report-only preflight returned a conflict'
}
if ($supervisorPreflightOutput) {
  $supervisorPreflightOutput | Out-Host
}

Write-Host '  Freezing canonical prefix and spool inventory:'
$bridgeSafetyBaseline = New-WdBridgeSafetyBaseline `
  -RuntimeRoot ([string]$manifest.runtime_root) `
  -SnapshotRuntimeRoot ([string]$snapshot.runtime_root) `
  -RecoveryStateRoot ([string]$snapshot.recovery_state_root) `
  -ToolsConflictPath ([string]$toolsConfig.replacement_conflict_path) `
  -WatcherConflictRoot ([string]$snapshot.watchers.replacement_conflict_root)
Write-Host (
  '    canonical prefix={0} bytes; spool={1} immutable file(s)' -f
    [int64]$bridgeSafetyBaseline.canonical.prefix_length,
    @($bridgeSafetyBaseline.spool).Count
)

if (-not $RunId) {
  $RunId = 'wd-reboot-' + (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
}
if ($RunId -cnotmatch '^[A-Za-z0-9._-]{1,128}$') {
  throw 'RunId must match ^[A-Za-z0-9._-]{1,128}$'
}
$handshakeDirectory = Join-Path $laneAttestationPaths.HandshakeRoot $RunId
if (Test-Path -LiteralPath $handshakeDirectory) {
  throw "refusing to reuse an existing reboot handshake generation: $handshakeDirectory"
}
Write-Host '=== whole-fleet preflight passed ===' -ForegroundColor Green

Write-Host ''
Write-Host 'Update and launch plan:' -ForegroundColor Cyan
Write-Host ("  Codex: codex update (once); {0}" -f $codexUpdateStatus)
Write-Host ("  Claude Code: claude update (once); {0}" -f $claudeUpdateStatus)
Write-Host ("  Grok Build: grok update (once); {0}; optional, a failure is recorded and lanes still launch; then resolve the authenticated CLI provider default" -f $grokUpdateStatus)
foreach ($state in $laneStates) {
  Write-Host (
    "  {0}: {1}/{2}; {3}" -f
      $state.lane.agent,
      $state.lane.model,
      $state.lane.effort,
      $(if (@($state.live).Count -eq 1) { 'idempotent skip (already live)' } else { 'launch in WT' })
  )
}
Write-Host (
  "  codex-tools-1: {0}" -f $(
    if ($restoreSupervisorOff) {
      'Supervisor OFF: the non-elevated -Auto wrapper starts or verifies it after this restore'
    } elseif ($toolsLive.Count -eq 1) {
      'supervisor-managed current generation is live'
    } elseif ($toolsStarting.Count -eq 1) {
      'supervisor-managed current generation is starting'
    } elseif ($toolsStale.Count -eq 1) {
      'ask WD-Supervisor to replace stale generation'
    } else {
      'ask WD-Supervisor to restore'
    }
  )
)
Write-Host (
  "  WD-Supervisor: {0}" -f $(
    if ($restoreSupervisorOff) {
      'Supervisor OFF: stays exactly Disabled; never registered, enabled or started by restore'
    } elseif ([bool]$supervisorTaskActivation.enable_after_restore) {
      'enable exact task only after verified fleet restore'
    } else {
      'leave exact enabled task enabled'
    }
  )
)

if ($DryRun) {
  Assert-WdBridgeSafetyBaseline -Baseline $bridgeSafetyBaseline
  if (-not $NoBridgeConversation) {
    Write-Host '  Bridge conversation: would open a deduplicated colored read-only window before restore; not a success indicator.'
  }
  Write-Host ''
  Write-Host 'DRY RUN: no updates, file writes, task starts, WT tabs, or agent processes were started.' -ForegroundColor Yellow
  return
}

$mutex = [System.Threading.Mutex]::new(
  $false,
  'Global\WaggleDanceFleetRebootControlV2'
)
$mutexAcquired = $false
try {
  $mutexAcquired = Enter-WdFleetRebootMutex -Mutex $mutex
  if (-not $mutexAcquired) {
    throw 'another WaggleDance fleet reboot-control run is already active'
  }
  Assert-WdBridgeSafetyBaseline -Baseline $bridgeSafetyBaseline
  if (Test-Path -LiteralPath $handshakeDirectory) {
    throw "reboot handshake generation appeared after preflight: $handshakeDirectory"
  }
  $lockedProcesses = Get-AllProcessSnapshots
  foreach ($state in $laneStates) {
    $lockedLaneProcesses = @(
      Get-LaneProcesses -Lane $state.lane -Processes $lockedProcesses
    )
    if (-not (Test-WdProcessIdentitySetExact `
        -Expected @($state.live) `
        -Actual $lockedLaneProcesses
      )) {
      throw "lane process state changed after preflight: $($state.lane.agent)"
    }
  }
  $lockedToolsState = Get-ToolsProcessState `
    -ToolsConfig $toolsConfig `
    -Generation $bundleGeneration `
    -Processes $lockedProcesses `
    -BundleLauncherScript $bundleToolsLauncher
  foreach ($category in @('current', 'starting', 'stale', 'legacy')) {
    if (-not (Test-WdProcessIdentitySetExact `
        -Expected @($toolsProcessState.$category) `
        -Actual @($lockedToolsState.$category)
      )) {
      throw "Tools process state changed after preflight: $category"
    }
  }
  $lockedSupervisorTask = Get-WdSingleScheduledTask `
    -TaskName ([string]$toolsConfig.task_name)
  if (
    -not (Test-WdSupervisorTaskEnvelopeExact `
      -Task $lockedSupervisorTask `
      -ExpectedExecutable $expectedSupervisorExecutable `
      -ExpectedArguments $preflightSupervisorArguments `
      -ExpectedWorkingDirectory $expectedSupervisorWorkingDirectory `
      -ExpectedPrincipalSid $expectedSupervisorPrincipalSid `
      -ExpectedStartBoundary $expectedSupervisorStartBoundary) -or
    [bool]$lockedSupervisorTask.Settings.Enabled -ne
      [bool]$supervisorTask.Settings.Enabled -or
    [string]$lockedSupervisorTask.State -cne [string]$supervisorTask.State
  ) {
    throw 'WD-Supervisor task state changed after preflight'
  }
  $lockedStandingTask = Get-WdSingleScheduledTask `
    -TaskName ([string]$containment.standing_task)
  if (
    [bool]$lockedStandingTask.Settings.Enabled -ne
      [bool]$containment.required_enabled -or
    [string]$lockedStandingTask.State -cne [string]$containment.required_state
  ) {
    throw 'merge-driver standing HOLD changed after preflight'
  }
  $lockedApplyDrivers = @(
    $lockedProcesses | Where-Object {
      ([string]$_.CommandLine).IndexOf(
        'Invoke-BridgeMergeDriver.ps1',
        [StringComparison]::OrdinalIgnoreCase
      ) -ge 0 -and
      (Test-ContainsApplySwitch ([string]$_.CommandLine))
    }
  )
  if ($lockedApplyDrivers.Count -gt 0) {
    throw 'merge-driver Apply process appeared after preflight'
  }
  $lockedLegacyTask = Get-OptionalScheduledTask `
    -TaskName ([string]$containment.legacy_task)
  if ($lockedLegacyTask -and [bool]$lockedLegacyTask.Settings.Enabled) {
    foreach ($action in @($lockedLegacyTask.Actions)) {
      if (-not (Test-DirectLegacyDriverAction `
          -Execute ([string]$action.Execute) `
          -Arguments ([string]$action.Arguments) `
          -ExpectedScript ([string]$containment.legacy_script)
        )) {
        throw 'legacy merge-driver task changed after preflight'
      }
    }
  }

  $watcherPlan = @{}
  if ($wdLimitedOwnsPublisher) {
    $watcherPlan = @{SupervisedLaneStates=$laneStates; AttestationPaths=$laneAttestationPaths}
    if ($wdRestoreChannel) { $watcherPlan.RestoreChannel = $wdRestoreChannel }
  }
  $nativeWakePins =
    Initialize-WdFleetWakeGeneration -BundleRoot $PSScriptRoot -FilePins $deploymentAnchor.files `
      -ExpectedManifestHash $bundleManifestAnchor -BootStartedUtc $fleetBootStartedUtc `
      -HandshakeDirectory $handshakeDirectory -LogDirectory (Split-Path -Parent $bridgeSafetyBaseline.canonical.path) @watcherPlan
  if (-not $NoBridgeConversation) {
    try {
      $conversationProcess = Start-WdBridgeConversationWindow `
        -HostExecutable (Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe') `
        -ViewerPath (Join-Path $PSScriptRoot 'Show-WdBridgeConversation.ps1') `
        -ReaderPath (Join-Path $PSScriptRoot 'tools-bootstrap\.agent-bridge\bin\BridgeIncrementalReader.ps1') `
        -RuntimeRoot ([string]$manifest.runtime_root) `
        -WakeFleetPath (Join-Path $handshakeDirectory 'wake-fleet.json')
      Write-Host ("  Bridge conversation window: viewer requested PID {0}; read-only, restore still in progress" -f $conversationProcess.Id)
    } catch {
      Write-Warning ("Conversation window could not open; restore is not yet verified: {0}" -f $_.Exception.Message)
    }
  }
  if ($wdLimitedOwnsPublisher) {
    Write-Host 'The Limited wrapper owns the wake publisher for this restore.'
  } else {
    # Direct Apply publishes once, after the viewer can open and before starting any lane.
    Write-Host 'Building the first wake index for this fleet run...'
    try {
      $global:LASTEXITCODE = 1
      $wakePublication = @(& (Join-Path $PSScriptRoot 'Invoke-WdBridgePython.ps1') `
        -Tool 'tools/wd_wake_first_publication.py' -VerifyPackage `
        --run-directory $handshakeDirectory --log $bridgeSafetyBaseline.canonical.path)
      if ($global:LASTEXITCODE -ne 0 -or $wakePublication.Count -ne 1) {
        throw "First publication exited with code $global:LASTEXITCODE"
      }
      $wakeReady = $wakePublication[0] | ConvertFrom-Json -ErrorAction Stop
      if ($wakeReady -isnot [pscustomobject] -or $wakeReady.schema -isnot [string] -or
          $wakeReady.state -isnot [string] -or $wakeReady.fleet_run_id -isnot [string] -or
          $wakeReady.generation -isnot [string] -or $wakeReady.generation -cnotmatch '\A[0-9a-f]{32}\z' -or
          $wakeReady.boundary.log.generation -isnot [string] -or
          $wakeReady.schema -cne 'wd.wake-index-state.v1' -or $wakeReady.state -cne 'ready' -or
          $wakeReady.fleet_run_id -cne $RunId -or !$wakeReady.boundary -or
          $wakeReady.boundary.log.generation -cne $wakeReady.generation) {
        throw 'First publication returned an unexpected boundary'
      }
    } catch {
      Write-Warning ("Wake index unavailable for this run: {0}" -f $_.Exception.Message)
    }
  }
  # Console containment -Apply disables and stops the legacy merge-driver loop and rewrites two task
  # actions, so under the standing Supervisor OFF it never runs: no scheduled task is mutated. The
  # read-only containment plan and the read-only merge-driver HOLD verification above ran in preflight.
  if (-not $restoreSupervisorOff) {
    Write-Host 'Applying scheduled-task console containment and merge-driver HOLD...' -ForegroundColor Cyan
    $taskConsoleApply = @(& $taskConsoleContainment -Apply)
    if ($taskConsoleApply.Count -ne 1 -or
        [string]$taskConsoleApply[0].schema -cne
          'wd.task-console-containment.v1' -or
        -not [bool]$taskConsoleApply[0].applied) {
      throw 'scheduled-task console containment did not return an applied record'
    }
    $taskConsoleApply[0] | Format-List | Out-Host
  }
  else {
    Write-Host 'Supervisor OFF: scheduled-task console containment not applied; no task is disabled, stopped or rewritten.' -ForegroundColor Yellow
  }

  if (-not $restoreSupervisorOff) {
    Write-Host 'Registering the exact hidden WD-Supervisor action...' -ForegroundColor Cyan
    & $scheduledTaskRegistration `
      -Apply `
      -SupervisorScript ([string]$toolsConfig.supervisor_script) `
      -SupervisorWorkingDirectory $expectedSupervisorWorkingDirectory
    $registeredSupervisorTask = Get-WdSingleScheduledTask `
      -TaskName ([string]$toolsConfig.task_name)
    if (
      -not (Test-WdSupervisorTaskEnvelopeExact `
        -Task $registeredSupervisorTask `
        -ExpectedExecutable $expectedSupervisorExecutable `
        -ExpectedArguments $expectedSupervisorArguments `
        -ExpectedWorkingDirectory $expectedSupervisorWorkingDirectory `
        -ExpectedPrincipalSid $expectedSupervisorPrincipalSid `
        -ExpectedStartBoundary $expectedSupervisorStartBoundary) -or
      [bool]$registeredSupervisorTask.Settings.Enabled -ne
        [bool]$supervisorTask.Settings.Enabled
    ) {
      throw 'WD-Supervisor hidden action registration postcondition failed'
    }
  }

  # Preflight can take minutes. A native session may have started since then.
  $codexUpdateStatus = Get-WdCliUpdateStatus -Provider codex -Skip:$SkipCliUpdate
  if ($codexUpdateStatus -ceq 'pending') {
    Write-Host ''
    $codexUpdateCurrentPath = Resolve-WdNpmUpdateShim -Name 'codex.cmd'
    if (
      -not $codexUpdateCurrentPath.Equals(
        $codexUpdatePath,
        [StringComparison]::OrdinalIgnoreCase
      ) -or
      (Get-FileHash -LiteralPath $codexUpdateCurrentPath -Algorithm SHA256).Hash -cne
        $codexUpdateHash
    ) {
      throw 'Codex npm update shim changed after preflight'
    }
    Write-Host 'Updating Codex CLI once...' -ForegroundColor Cyan
    # Invoke the trusted installed npm entry point. Native inventory is checked
    # again below; the shim can itself dispatch to codex.exe.
    $codexUpdateStatus = Get-WdCliUpdateStatus -Provider codex -Skip:$SkipCliUpdate
    if ($codexUpdateStatus -ceq 'pending') {
      try {
        [void](Invoke-CheckedNative -Path $codexUpdateCurrentPath -Arguments @('update') -Label 'codex update')
        $codexUpdateStatus = 'updated'
      } catch {
        $codexUpdateStatus = 'failed'
        Write-Warning 'codex update: failed; fleet launch aborted'
        throw
      }
    }
  }
  Write-Host ("  codex update: {0}" -f $codexUpdateStatus)
  $claudeUpdateStatus = Get-WdCliUpdateStatus -Provider claude -Skip:$SkipCliUpdate
  if ($claudeUpdateStatus -ceq 'pending') {
    $claudeUpdateCurrentPath = Resolve-WdNpmUpdateShim -Name 'claude.cmd'
    if (
      -not $claudeUpdateCurrentPath.Equals(
        $claudeUpdatePath,
        [StringComparison]::OrdinalIgnoreCase
      ) -or
      (Get-FileHash -LiteralPath $claudeUpdateCurrentPath -Algorithm SHA256).Hash -cne
        $claudeUpdateHash
    ) {
      throw 'Claude Code npm update shim changed after preflight'
    }
    Write-Host 'Updating Claude Code once...' -ForegroundColor Cyan
    $claudeUpdateStatus = Get-WdCliUpdateStatus -Provider claude -Skip:$SkipCliUpdate
    if ($claudeUpdateStatus -ceq 'pending') {
      try {
        [void](Invoke-CheckedNative -Path $claudeUpdateCurrentPath -Arguments @('update') -Label 'claude update')
        $claudeUpdateStatus = 'updated'
      } catch {
        $claudeUpdateStatus = 'failed'
        Write-Warning 'claude update: failed; fleet launch aborted'
        throw
      }
    }
  }
  Write-Host ("  claude update: {0}" -f $claudeUpdateStatus)
  $codexAfterPath = Resolve-ApplicationPath -Name 'codex.cmd'
  $claudeAfterPath = Resolve-ApplicationPath -Name 'claude.cmd'
  $wtPath = Resolve-ApplicationPath -Name 'wt.exe'
  if (
    -not $codexAfterPath.Equals(
      $codexPath,
      [StringComparison]::OrdinalIgnoreCase
    ) -or
    -not $claudeAfterPath.Equals(
      $claudePath,
      [StringComparison]::OrdinalIgnoreCase
    )
  ) {
    throw 'CLI update changed a trusted native executable path'
  }
  $codexAfterHash = (
    Get-FileHash -LiteralPath $codexAfterPath -Algorithm SHA256
  ).Hash
  $claudeAfterHash = (
    Get-FileHash -LiteralPath $claudeAfterPath -Algorithm SHA256
  ).Hash
  if (
    ($codexUpdateStatus -cne 'updated' -and $codexAfterHash -cne $codexHash) -or
    ($claudeUpdateStatus -cne 'updated' -and $claudeAfterHash -cne $claudeHash)
  ) {
    throw 'CLI executable bytes changed during a skipped update phase'
  }
  Write-Host 'Verifying CLI versions after the update phase...' -ForegroundColor Cyan
  $codexAfterVersion = Invoke-CheckedNative `
    -Path $codexAfterPath `
    -Arguments @('--version') `
    -Label 'codex post-update version probe'
  $claudeAfterVersion = Invoke-CheckedNative `
    -Path $claudeAfterPath `
    -Arguments @('--version') `
    -Label 'claude post-update version probe'
  Write-Host 'Updating Grok Build once...' -ForegroundColor Cyan
  $grokUpdateRecord = Invoke-WdGrokCliUpdateOptional `
    -Wrapper (Join-Path $PSScriptRoot 'Invoke-WdBridgePython.ps1') -Skip:$SkipCliUpdate
  $grokUpdateStatus = [string]$grokUpdateRecord.update_status
  Write-Host ("  grok update: {0}" -f $grokUpdateStatus)
  $cliVersionPath = Join-Path $machineRoot 'WD_CLI_VERSIONS_CURRENT.json'
  $cliVersionTemporary = "$cliVersionPath.$PID.tmp"
  $cliVersionRecord = [ordered]@{
    schema_version = 1
    verified_at_utc = [DateTime]::UtcNow.ToString('o')
    update_status = $(if ($codexUpdateStatus -ceq $claudeUpdateStatus -and $codexUpdateStatus -ceq $grokUpdateStatus) { $codexUpdateStatus } else { 'mixed' })
    codex = [ordered]@{
      update_status = $codexUpdateStatus
      before = $codexVersion
      after = $codexAfterVersion
      executable = $codexAfterPath
      update_executable = $codexUpdatePath
      before_sha256 = $codexHash
      after_sha256 = $codexAfterHash
      update_command = 'codex update'
    }
    claude_code = [ordered]@{
      update_status = $claudeUpdateStatus
      before = $claudeVersion
      after = $claudeAfterVersion
      executable = $claudeAfterPath
      update_executable = $claudeUpdatePath
      before_sha256 = $claudeHash
      after_sha256 = $claudeAfterHash
      update_command = 'claude update'
    }
    grok_build = $grokUpdateRecord
  }
  try {
    $cliVersionRecord |
      ConvertTo-Json -Depth 6 |
      Set-Content -LiteralPath $cliVersionTemporary -Encoding UTF8
    Move-Item -LiteralPath $cliVersionTemporary -Destination $cliVersionPath -Force
  } finally {
    if (Test-Path -LiteralPath $cliVersionTemporary -PathType Leaf) {
      Remove-Item -LiteralPath $cliVersionTemporary -Force -ErrorAction SilentlyContinue
    }
  }

  if (-not $restoreSupervisorOff) {
    Write-Host ''
    Write-Host 'Bootstrapping four bridge watchers and Tools through the Limited WD-Supervisor task...' -ForegroundColor Cyan
    $supervisorBootstrapResult = Invoke-WdSupervisorTaskBootstrapHeld `
      -TaskName ([string]$toolsConfig.task_name) `
      -ExpectedExecutable $expectedSupervisorExecutable `
      -ExpectedArguments $expectedSupervisorArguments `
      -ExpectedWorkingDirectory $expectedSupervisorWorkingDirectory `
      -ExpectedPrincipalSid $expectedSupervisorPrincipalSid `
      -ExpectedStartBoundary $expectedSupervisorStartBoundary
    Write-Host (
      '  Limited bootstrap: last_result={0}; WD-Supervisor returned to Disabled/HOLD' -f
        [int64]$supervisorBootstrapResult.last_task_result
    )
    Start-Sleep -Milliseconds 500
    $supervisorVerifyParameters = [hashtable]$supervisorPlan.verify_parameters
    $supervisorVerifyOutput = @(
      & ([string]$supervisorPlan.verify_script) @supervisorVerifyParameters
    )
    if (@($supervisorVerifyOutput | Where-Object {
          [string]$_ -cmatch '(^|\s)CONFLICT(\s|$)'
        }).Count -gt 0) {
      throw 'supervisor post-bootstrap report returned a conflict'
    }
    if ($supervisorVerifyOutput) {
      $supervisorVerifyOutput | Out-Host
    }

    Write-Host 'Waiting for the supervisor-managed Tools consumer...' -ForegroundColor Cyan
    $toolsNowState = Wait-WdToolsCurrentProcess `
      -ToolsConfig $toolsConfig `
      -Generation $bundleGeneration `
      -TimeoutSeconds ([int]$toolsConfig.wait_seconds) `
      -BundleLauncherScript $bundleToolsLauncher
    Write-ToolsReadinessWarning -ToolsConfig $toolsConfig
  }

  Write-Host 'Resolving the current Grok model...' -ForegroundColor Cyan
  $grokModelRecord = Invoke-WdGrokModelResolutionOptional `
    -Resolver $resolver -OutputDirectory ([string]$manifest.grok_output_directory) `
    -GuidePath ([string]$manifest.grok_markdown)
  if ($grokModelRecord.status -ceq 'verified') {
    Write-Host ("  Grok model: {0}" -f $grokModelRecord.model)
  } else {
    Write-Host '  Grok model: unavailable (Grok is optional; the native lanes still launch)'
  }

  $launchStartedUtc = [DateTimeOffset]::UtcNow
  $launched = @()
  foreach ($state in $laneStates) {
    if (@($state.live).Count -eq 1) {
      Write-Host ("Skipping already-live lane {0}" -f $state.lane.agent)
      continue
    }
    $wtArguments = @(
      '-w', 'new',
      'new-tab',
      '--inheritEnvironment',
      '--title', [string]$state.lane.agent,
      '--suppressApplicationTitle',
      '-d', [string]$state.lane.worktree,
      $expectedSupervisorExecutable,
      '-STA',
      '-NoProfile',
      '-ExecutionPolicy', 'Bypass',
      '-File', $agentLauncher,
      '-ManifestPath', $ManifestPath,
      '-Agent', [string]$state.lane.agent,
      '-RunId', $RunId,
      '-HandshakeDirectory', $handshakeDirectory,
      '-ExpectedManifestHash', $bundleManifestAnchor
    )
    Write-Host ("Launching {0}..." -f $state.lane.agent) -ForegroundColor Cyan
    if ($nativeWakePins -and ($state.native_lead -or $nativeWakePins.NativeMonitorAgents -ccontains $state.lane.agent)) {
      $wtArguments += @('-WakeFleetRecordSha256', $nativeWakePins.FleetRecordSha256,
        '-WakeLogGeneration', $nativeWakePins.LogGeneration)
    }
    if ($ExternalSessionsPath) {
      $wtArguments += @('-ExternalSessionsPath', $ExternalSessionsPath,
        '-ExternalSessionsHash', $ExternalSessionsHash)
    }
    $wtCommandLine = Join-WdTerminalArguments -Arguments $wtArguments
    [void](Start-Process -FilePath $wtPath -ArgumentList $wtCommandLine -PassThru)
    $launched += [string]$state.lane.agent
  }

  if ($launched.Count -gt 0) {
    $deadline = (Get-Date).AddSeconds($HandshakeTimeoutSeconds)
    $pending = @($launched)
    do {
      $pending = @($pending | Where-Object {
        -not (Test-Path -LiteralPath (
          Join-Path $handshakeDirectory ("{0}.json" -f $_)
        ) -PathType Leaf)
      })
      if ($pending.Count -gt 0) {
        Start-Sleep -Milliseconds 250
      }
    } while ($pending.Count -gt 0 -and (Get-Date) -lt $deadline)
    if ($pending.Count -gt 0) {
      throw "bridge bootstrap handshake timed out for: $($pending -join ', ')"
    }
    foreach ($launchedAgent in $launched) {
      $launchedState = @(
        $laneStates |
          Where-Object { [string]$_.lane.agent -ceq [string]$launchedAgent }
      )[0]
      $lane = $launchedState.lane
      $handshakePath = Join-Path $handshakeDirectory ("{0}.json" -f $launchedAgent)
      $handshake = Get-Content -LiteralPath $handshakePath -Raw |
        ConvertFrom-Json -ErrorAction Stop
      $expectedCliExecutable = Resolve-ApplicationPath -Name ([string]$lane.cli)
      $expectedCliHash = (
        Get-FileHash -LiteralPath $expectedCliExecutable -Algorithm SHA256
      ).Hash
      if (
        [int]$handshake.schema_version -ne 1 -or
        [string]$handshake.status -cne 'bridge_bootstrapped' -or
        [string]$handshake.agent -cne [string]$lane.agent -or
        [string]$handshake.agent_uuid -cne [string]$lane.agent_uuid -or
        [string]$handshake.role -cne [string]$lane.role -or
        [string]$handshake.run_id -cne $RunId -or
        [string]$handshake.session_id -cne $RunId -or
        [string]$handshake.branch -cne [string]$launchedState.actual_branch -or
        [string]$handshake.head -cne [string]$launchedState.actual_head -or
        [string]$handshake.baseline_branch -cne [string]$lane.branch -or
        [string]$handshake.baseline_head -cne [string]$lane.head -or
        [string]$handshake.resume_policy -cne [string]$lane.resume_policy -or
        [string]$handshake.model_selection -cne $(if ([string]$Lane.model -ceq 'native') { 'native_resume_or_default' } else { 'explicit' }) -or
        [string]$handshake.model -cne [string]$lane.model -or
        [string]$handshake.effort -cne [string]$lane.effort -or
        -not ([string]$handshake.cli_executable).Equals(
          $expectedCliExecutable,
          [System.StringComparison]::OrdinalIgnoreCase
        ) -or
        [string]$handshake.cli_executable_sha256 -cne $expectedCliHash -or
        -not (Test-WdJsonBooleanTrue `
          -Object $handshake `
          -Name 'target_state_manifested') -or
        -not (Test-WdJsonBooleanTrue -Object $handshake -Name 'append_canary') -or
        [string]$handshake.append_canary_task_id -cne
          "wd-append-canary-$RunId" -or
        -not (Test-WdJsonIntegerRange `
          -Object $handshake `
          -Name 'append_canary_latency_ms' `
          -Minimum 0 `
          -Maximum 5000) -or
        [string]$handshake.bundle_generation -cne $bundleGeneration -or
        [string]$handshake.target_state_id -cne [string]$targetState.id -or
        [string]$handshake.target_state_sha256 -cne [string]$targetState.sha256 -or
        [string]$handshake.target_state_image_sha256 -cne
          [string]$targetState.image_sha256 -or
        [string]$handshake.target_state_image_delivery -cne $(
          if ([string]$lane.cli -ceq 'codex.cmd') {
            'codex_cli_initial_image'
          } else {
            'claude_initial_read_visual'
          }
        ) -or
        -not (Test-WdJsonBooleanTrue `
          -Object $handshake `
          -Name 'target_state_image_initial_turn_only') -or
        -not ([string]$handshake.worktree).Equals(
          [string]$lane.worktree,
          [System.StringComparison]::OrdinalIgnoreCase
        )
      ) {
        throw "bridge bootstrap handshake identity mismatch for $launchedAgent"
      }
      try {
        $createdUtc = ConvertTo-UtcDateTimeOffset `
          -Value $handshake.created_at_utc `
          -Label "bridge bootstrap handshake creation for $launchedAgent"
      } catch {
        throw "bridge bootstrap handshake is stale or malformed for $launchedAgent"
      }
      if ($createdUtc -lt $launchStartedUtc.AddSeconds(-5)) {
        throw "bridge bootstrap handshake is stale or malformed for $launchedAgent"
      }
      $canaryCreatedUtc = ConvertTo-UtcDateTimeOffset `
        -Value $handshake.append_canary_event_utc `
        -Label "append canary creation for $launchedAgent"
      if (
        $canaryCreatedUtc -lt $launchStartedUtc.AddSeconds(-5) -or
        $canaryCreatedUtc -gt $createdUtc
      ) {
        throw "append canary is stale or malformed for $launchedAgent"
      }
      $handshakePid = 0
      if (
        -not [int]::TryParse([string]$handshake.pid, [ref]$handshakePid) -or
        $handshakePid -le 0 -or
        $null -eq (Get-Process -Id $handshakePid -ErrorAction SilentlyContinue)
      ) {
        throw "bridge bootstrap handshake process is not alive for $launchedAgent"
      }
    }
  }

  # The UI prompt watcher is intentionally separate from the four bridge
  # watchers. Start it only after every newly launched interactive lane has
  # completed and passed its bridge-bootstrap handshake.
  $promptWatcherAvailable = $false
  if ($promptWatcherRequired) {
  $promptWatcherApplyState = Get-WdCodexPromptWatcherState `
    -Processes (Get-AllProcessSnapshots) `
    -WatcherScript $promptWatcherScript `
    -TargetTitle $promptWatcherTargetTitle `
    -LogPath $promptWatcherLogPath `
    -ExpectedExecutable $expectedSupervisorExecutable
  if ([string]$promptWatcherApplyState.action -ceq 'conflict') {
    throw "Codex Lead prompt watcher conflict before launch: $($promptWatcherApplyState.summary)"
  }
  if ([string]$promptWatcherApplyState.action -ceq 'launch') {
    [void](Assert-WdFleetPathWithoutReparse `
        -Path $promptWatcherRecoveryRoot `
        -TrustedRoot ([IO.Path]::GetPathRoot($promptWatcherRecoveryRoot)) `
        -ExpectedType Directory)
    if (-not (Test-Path -LiteralPath $promptWatcherLogDirectory -PathType Container)) {
      [void](New-Item `
          -ItemType Directory `
          -Path $promptWatcherLogDirectory `
          -Force `
          -ErrorAction Stop)
    }
    [void](Assert-WdFleetPathWithoutReparse `
        -Path $promptWatcherLogDirectory `
        -TrustedRoot ([IO.Path]::GetPathRoot($promptWatcherLogDirectory)) `
        -ExpectedType Directory)
    $promptWatcherArguments = @(
      '-w', 'new',
      'new-tab',
      '--inheritEnvironment',
      '--title', $promptWatcherWindowTitle,
      '--suppressApplicationTitle',
      '-d', 'C:\Python',
      $expectedSupervisorExecutable,
      '-NoProfile',
      '-ExecutionPolicy', 'Bypass',
      '-File', $promptWatcherScript,
      '-AllowAll',
      '-NoAllNighter',
      '-TabTitle', $promptWatcherTargetTitle,
      '-LogPath', $promptWatcherLogPath
    )
    Write-Host (
      "Launching DANGEROUS AllowAll prompt watcher for $promptWatcherTargetTitle..."
    ) -ForegroundColor Yellow
    [void](Start-Process `
        -FilePath $wtPath `
        -ArgumentList $promptWatcherArguments `
        -PassThru `
        -ErrorAction Stop)
  } else {
    Write-Host 'Keeping the existing canonical Codex Lead prompt watcher.'
  }

  $promptWatcherDeadline = (Get-Date).AddSeconds(45)
  do {
    $promptWatcherFinalState = Get-WdCodexPromptWatcherState `
      -Processes (Get-AllProcessSnapshots) `
      -WatcherScript $promptWatcherScript `
      -TargetTitle $promptWatcherTargetTitle `
      -LogPath $promptWatcherLogPath `
      -ExpectedExecutable $expectedSupervisorExecutable
    if ([string]$promptWatcherFinalState.action -ceq 'conflict') {
      throw "Codex Lead prompt watcher conflict after launch: $($promptWatcherFinalState.summary)"
    }
    if ([string]$promptWatcherFinalState.action -cne 'current') {
      Start-Sleep -Milliseconds 250
    }
  } while (
    [string]$promptWatcherFinalState.action -cne 'current' -and
    (Get-Date) -lt $promptWatcherDeadline
  )
  $promptWatcherAvailable = (
    [string]$promptWatcherFinalState.action -ceq 'current'
  )
  if (-not $promptWatcherAvailable) {
    Write-Warning (
      'Codex Lead prompt watcher did not reach the exact one-process state. ' +
      'The four interactive lanes and Tools remain valid; unattended Lead ' +
      'prompt approval is disabled until a later -Auto run reconciles it.'
    )
  }

  }

  $finalProcesses = Get-AllProcessSnapshots
  $promptWatcherFinalState = Get-WdCodexPromptWatcherState `
    -Processes $finalProcesses `
    -WatcherScript $promptWatcherScript `
    -TargetTitle $promptWatcherTargetTitle `
    -LogPath $promptWatcherLogPath `
    -ExpectedExecutable $expectedSupervisorExecutable
  [void](Get-WdLeadPromptWatcherPolicy `
    -Lane $leadPromptWatcherLane[0].lane -WatcherState $promptWatcherFinalState)
  $promptWatcherAvailable = (
    $promptWatcherRequired -and [string]$promptWatcherFinalState.action -ceq 'current'
  )
  foreach ($state in $laneStates) {
    $finalLaneProcesses = @(
      Get-LaneProcesses -Lane $state.lane -Processes $finalProcesses
    )
    if (
      $finalLaneProcesses.Count -ne 1 -or
      -not (Test-LaneGenerationAttestation `
        -Lane $state.lane `
        -Process $finalLaneProcesses[0] @laneAttestationPaths)
    ) {
      throw "final lane generation verification failed for $($state.lane.agent)"
    }
  }
  if (-not $restoreSupervisorOff) {
    $finalToolsState = Get-ToolsProcessState `
      -ToolsConfig $toolsConfig `
      -Generation $bundleGeneration `
      -Processes $finalProcesses `
      -BundleLauncherScript $bundleToolsLauncher
    if (
      @($finalToolsState.current).Count -ne 1 -or
      @($finalToolsState.starting).Count -ne 0 -or
      @($finalToolsState.stale).Count -ne 0 -or
      @($finalToolsState.legacy).Count -ne 0
    ) {
      throw 'final Tools generation verification failed before task activation'
    }

    $finalSupervisorOutput = @(
      & ([string]$supervisorPlan.verify_script) @supervisorVerifyParameters
    )
    if (@($finalSupervisorOutput | Where-Object {
          [string]$_ -cmatch '(^|\s)CONFLICT(\s|$)'
        }).Count -gt 0) {
      throw 'final supervisor report returned a conflict before task activation'
    }
    if ($finalSupervisorOutput) {
      $finalSupervisorOutput | Out-Host
    }
  }
  Assert-WdBridgeSafetyBaseline -Baseline $bridgeSafetyBaseline

  if (-not $restoreSupervisorOff) {
    $supervisorActivationResult = Enable-WdSupervisorTaskAfterRestore `
      -TaskName ([string]$toolsConfig.task_name) `
      -ExpectedExecutable $expectedSupervisorExecutable `
      -ExpectedArguments $expectedSupervisorArguments `
      -ExpectedWorkingDirectory $expectedSupervisorWorkingDirectory `
      -ExpectedPrincipalSid $expectedSupervisorPrincipalSid `
      -ExpectedStartBoundary $expectedSupervisorStartBoundary
    try {
      $postActivationSupervisorOutput = @(
        & ([string]$supervisorPlan.verify_script) @supervisorVerifyParameters
      )
      if (@($postActivationSupervisorOutput | Where-Object {
            [string]$_ -cmatch '(^|\s)CONFLICT(\s|$)'
          }).Count -gt 0) {
        throw 'supervisor report returned a conflict after scheduled-path proof'
      }
      Assert-WdBridgeSafetyBaseline -Baseline $bridgeSafetyBaseline
    } catch {
      $postActivationFailure = $_
      try {
        Set-WdSupervisorTaskHeld `
          -TaskName ([string]$toolsConfig.task_name) `
          -ExpectedExecutable $expectedSupervisorExecutable `
          -ExpectedArguments $expectedSupervisorArguments `
          -ExpectedWorkingDirectory $expectedSupervisorWorkingDirectory `
          -ExpectedPrincipalSid $expectedSupervisorPrincipalSid `
          -ExpectedStartBoundary $expectedSupervisorStartBoundary
      } catch {
        throw (
          "{0}; post-activation containment also failed: {1}" -f
            $postActivationFailure.Exception.Message,
            $_.Exception.Message
        )
      }
      throw $postActivationFailure
    }
    Write-Host (
      '  WD-Supervisor activation: changed={0}; state={1}; last_result={2}' -f
        [bool]$supervisorActivationResult.changed,
        [string]$supervisorActivationResult.state,
        [int64]$supervisorActivationResult.last_task_result
    )
  }

  if (-not $restoreSupervisorOff) {
    Write-Host ''
    Write-Host 'Verifying that the four bridge workers actually answer new requests...'
    & (Join-Path $PSScriptRoot 'Test-WdBridgeResponsiveness.ps1') `
      -RuntimeRoot ([string]$manifest.runtime_root) `
      -BridgeBin (Join-Path $PSScriptRoot 'tools-bootstrap\.agent-bridge\bin')
    Write-Host ("Fleet restore complete; run_id={0}; four worker replies verified" -f $RunId) -ForegroundColor Green
  } else {
    Write-Host ("Elevated fleet restore complete; run_id={0}; Supervisor OFF: WD-Supervisor untouched (Disabled). The four bridge watchers and Tools are NOT verified here; the non-elevated -Auto wrapper starts and verifies them next." -f $RunId) -ForegroundColor Yellow
  }
  if (@($laneStates | Where-Object { $_.lane.PSObject.Properties.Name -contains 'turn_mode' -and [string]$_.lane.turn_mode -ceq 'managed' }).Count) {
    Write-Host '  Managed lanes: bootstrap identity verified; inspect owner state and fresh turn receipt separately for wake health.'
  }
  Write-Host ("  windowed lanes launched: {0}" -f $(if ($launched.Count) { $launched -join ', ' } else { 'none (all already live)' }))
  Write-Host $(if ($restoreSupervisorOff) { '  Tools: Bridge Limited bootstrap from the non-elevated -Auto wrapper' } else { '  Tools: supervisor-managed' })
  if ($promptWatcherAvailable) {
    Write-Host (
      '  Codex Lead prompt watcher: PID {0}; DANGEROUS AllowAll' -f
        [int]$promptWatcherFinalState.exact[0].ProcessId
    )
  } elseif ($promptWatcherRequired) {
    Write-Warning (
      'Codex Lead prompt watcher: unavailable; fleet restore still succeeded'
    )
  } else {
    Write-Host '  Codex Lead prompt watcher: disabled; native permission policy applies'
  }
  Write-Host '  Merge driver: deliberate Disabled/HOLD containment preserved'
  Write-Host ("  CLI versions: Codex {0} -> {1}; Claude {2} -> {3}" -f $codexVersion, $codexAfterVersion, $claudeVersion, $claudeAfterVersion)
} finally {
  if ($mutexAcquired) {
    [void]$mutex.ReleaseMutex()
  }
  $mutex.Dispose()
}
