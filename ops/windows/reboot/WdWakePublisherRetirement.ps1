#requires -Version 5.1
# Cooperative retirement of the previous fleet run's wake publisher.
#
# A fleet start gets a new run directory and a new publisher, but the publisher of the
# previous start can still be running: its launcher is gone and only that launcher held its
# process handle. This helper keeps one owner record under the pinned handshake root, takes
# one lock for the whole change of owner, asks exactly the recorded previous publisher to end
# through its own run's stop marker, and starts the new publisher only when the previous one
# is proven over inside the caller's bound.
#
# It never ends a process, never picks a run by listing directories, and never treats a
# process number alone as an identity. The stop marker is the only signal it sends.
#
# Load WdWakePublisherLifecycle.ps1 first; this file calls its functions and loads nothing.
#
# Under the handshake root, fixed names:
#   wake-publisher-owner.lock   opened without sharing for the whole transition. Windows
#                               frees it when a launcher dies.
#   wake-publisher-owner.json   wd.wake-publisher-owner.v1, at most 4096 bytes, replaced
#                               atomically and only under the lock.
#
# Record states:
#   reserved   written before Start-WdWakePublisher is called for the run. It stays when that
#              call throws: a throw alone does not prove that no child exists.
#   active     written once the returned child's process number and start time are known
#   retired    the launcher that owned the child saw it end in order, or saw it end with
#              its own receipt that the wrapper was never invoked
#              (Close-WdWakePublisherOwner)
#
# Proofs that a recorded previous publisher is over, after its stop marker is written:
#   stopped    its run's own index state record, of that run and generation, says stopped
#   never      the record says reserved and the run has neither the lifecycle helper's
#              owner file nor an index folder nor a bootstrap receipt: process creation was
#              never reached, and the marker now refuses that run for good
#   not_invoked  the record says active, the run has the lifecycle helper's owner file, no
#              index folder, and its child's own bootstrap receipt for exactly this run and
#              generation: that child ended before it invoked the wrapper, so the run never
#              had a publisher. The receipt must name the child number and start time that
#              the launcher recorded from the process it started, and no live process may
#              have that identity. A receipt describes its own writer, so without a recorded
#              child to match it against it proves nothing: a reserved run with a receipt
#              stays pending. A receipt that cannot be read whole, names another run,
#              generation or child, or lies beside an index folder is no proof; neither is
#              a nonzero exit.
#   gone       the record says active, no live process has the recorded child number with
#              the recorded start time, the run has an index state record, and no live
#              process that could have written that record has the publisher number in it.
#              A child that is gone proves nothing about the publisher it started, so
#              without a state record there is no such proof.
#   recorded   the record says retired
#   previous_boot  this owner was written or witnessed on a different Windows kernel boot
#              of the same host. Even an unrecorded child cannot survive that transition.
#              If the previous directory or generation file was removed, surviving metadata
#              must still agree. The handoff leaves the old directory untouched.
# Without one of them inside the bound nothing is started, and the answer stays
# retirement_pending. An unresolved legacy owner without boot provenance is witnessed under
# the owner lock. That observation permits recovery only after a subsequent, proven boot.
#
# The caller passes the owner it observed (Get-WdWakePublisherOwner) before it decided to
# start. Under the lock the record must still name that run, or nothing is done: a launcher
# that was delayed cannot retire an owner that came after its observation.

function Assert-WdWakeRetirementHelper {
    foreach ($name in 'Get-WdWakePublisherPath', 'Read-WdWakePublisherJson', 'Get-WdWakePublisherPin',
        'Get-WdWakePublisherGeneration', 'Invoke-WdWakePublisherStopMarker', 'Get-WdWakePublisherOwnedRun',
        'Start-WdWakePublisher', 'Stop-WdWakePublisher', 'Get-WdWakePublisherBootstrapEnd',
        'Get-WdWakePublisherNotInvoked') {
        if (-not (Get-Command -Name $name -CommandType Function -ErrorAction SilentlyContinue)) {
            throw 'Load the wake publisher lifecycle helper before the retirement helper'
        }
    }
}

function Get-WdWakeOwnerField {
    param($Record, [string]$Name)
    if ($Record -isnot [pscustomobject]) { return $null }
    $property = $Record.PSObject.Properties[$Name]
    if ($null -eq $property) { return $null }
    return $property.Value
}

# The kernel BootIdentifier is the same OS observation used by bridge_runtime_deployment_gate.
# Pair it with the local Windows installation identity. Neither wall time nor PID reuse
# establishes a reboot. Hosts that cannot supply both keep the existing retirement proofs.
function Get-WdWakePublisherBootIdentity {
    try {
        if (-not ('WdWake.NativeBoot' -as [type])) {
            Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace WdWake {
    public static class NativeBoot {
        [StructLayout(LayoutKind.Sequential)]
        private struct BootEnvironment {
            public Guid BootIdentifier;
            public uint FirmwareType;
            public ulong BootFlags;
        }
        [DllImport("ntdll.dll")]
        private static extern int NtQuerySystemInformation(int informationClass,
            out BootEnvironment info, int size, out int returned);
        public static Guid Read() {
            BootEnvironment info;
            int returned;
            int status = NtQuerySystemInformation(90, out info,
                Marshal.SizeOf(typeof(BootEnvironment)), out returned);
            return status == 0 && returned >= 16 ? info.BootIdentifier : Guid.Empty;
        }
    }
}
'@
        }
        $boot = [WdWake.NativeBoot]::Read()
        $registry = [Microsoft.Win32.RegistryKey]::OpenBaseKey('LocalMachine', 'Registry64')
        try {
            $key = $registry.OpenSubKey('SOFTWARE\Microsoft\Cryptography')
            if ($null -eq $key) { return $null }
            try { $machine = [guid]$key.GetValue('MachineGuid') } finally { $key.Dispose() }
        } finally { $registry.Dispose() }
        if ($boot -ne [guid]::Empty -and $machine -ne [guid]::Empty) {
            return ($machine.ToString('N') + '/' + $boot.ToString('N'))
        }
    } catch { return $null }
}

function Test-WdWakePublisherBootIdentity {
    param($Identity)
    return ($Identity -is [string] -and
        $Identity -cmatch '\A(?!0{32}/)[0-9a-f]{32}/(?!0{32}\z)[0-9a-f]{32}\z')
}

function Test-WdWakePriorBoot {
    param($Recorded, $Current)
    return ((Test-WdWakePublisherBootIdentity $Recorded) -and (Test-WdWakePublisherBootIdentity $Current) -and
        $Recorded -cne $Current -and $Recorded.Split('/')[0] -ceq $Current.Split('/')[0])
}

function Test-WdWakeRetirementOwnerTimestamp {
    param($Written)
    if ($Written -is [DateTime]) { return $Written.Kind -eq [DateTimeKind]::Utc }
    if ($Written -isnot [string]) { return $false }
    $stamp = [DateTime]::MinValue
    return ([DateTime]::TryParseExact($Written, 'o', [CultureInfo]::InvariantCulture,
        [Globalization.DateTimeStyles]::RoundtripKind, [ref]$stamp) -and $stamp.Kind -eq [DateTimeKind]::Utc)
}

# Called with a previously validated parent. Access and other I/O errors must propagate.
function Test-WdWakeRetirementEntryAbsent {
    param([string]$Path)
    try { $null = [IO.File]::GetAttributes($Path); return $false }
    catch [IO.FileNotFoundException] { return $true }
}

# A run directory is the root plus the recorded name, nothing else. The name must be one
# plain path segment that Windows keeps as written.
function Get-WdWakeOwnerRunDirectory {
    param([string]$Root, [string]$RunId, [switch]$AllowMissing)
    if (!$RunId -or $RunId.Length -gt 128 -or $RunId -in '.', '..' -or
        $RunId.IndexOfAny([IO.Path]::GetInvalidFileNameChars()) -ge 0) { throw 'Invalid recorded fleet run name' }
    $directory = [IO.Path]::GetFullPath((Join-Path $Root $RunId))
    if ([IO.Path]::GetDirectoryName($directory) -ine $Root -or [IO.Path]::GetFileName($directory) -cne $RunId -or
        $RunId -match '[. ]\z|\A(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3])(?:\.|\z)') {
        throw 'Recorded fleet run is not a directory directly under the handshake root'
    }
    if ($AllowMissing -and (Test-WdWakeRetirementEntryAbsent $directory)) { return $null }
    return Get-WdWakePublisherPath $directory -Directory
}

function Open-WdWakeOwnerLock {
    param([string]$Root, [int]$TimeoutMilliseconds)
    $path = Join-Path $Root 'wake-publisher-owner.lock'
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        if ([IO.Directory]::Exists($path) -or ([IO.File]::Exists($path) -and
            ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint))) {
            throw 'Expected a plain publisher owner lock'
        }
        try { return [IO.File]::Open($path, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] {
            if (($_.Exception.GetBaseException().HResult -band 65535) -notin 32, 33) { throw }
        }
        if ($clock.ElapsedMilliseconds -ge $TimeoutMilliseconds) { return $null }
        Start-Sleep -Milliseconds 25
    }
}

function Read-WdWakeOwnerRecord {
    param([string]$Root)
    $path = Join-Path $Root 'wake-publisher-owner.json'
    if ([IO.Directory]::Exists($path)) { throw 'Expected a plain publisher owner record' }
    if (![IO.File]::Exists($path)) { return $null }
    $raw = Read-WdWakePublisherJson $path 4096
    $record = [ordered]@{}
    foreach ($name in 'schema', 'fleet_run_id', 'generation', 'state', 'child_pid', 'child_start_ticks', 'written_utc', 'boot_identity') {
        $record[$name] = Get-WdWakeOwnerField $raw $name
    }
    $ticks = $record.child_start_ticks
    $boot = $record.boot_identity
    if ($null -ne $boot -and !(Test-WdWakePublisherBootIdentity $boot)) {
        throw 'Invalid publisher owner boot identity'
    }
    if ($record.schema -isnot [string] -or $record.schema -cne 'wd.wake-publisher-owner.v1' -or
        $record.fleet_run_id -isnot [string] -or
        $record.generation -isnot [string] -or $record.generation -cnotmatch '\A[0-9a-f]{32}\z' -or
        $record.state -isnot [string] -or $record.state -cnotin @('reserved', 'active', 'retired') -or
        ($null -eq $record.child_pid) -ne ($null -eq $ticks) -or
        ($null -ne $record.child_pid -and ((($record.child_pid -isnot [int]) -and ($record.child_pid -isnot [long])) -or
            $record.child_pid -lt 1 -or $record.child_pid -gt [int]::MaxValue -or
            $ticks -isnot [string] -or $ticks -cnotmatch '\A[0-9]{1,18}\z'))) {
        throw 'Invalid publisher owner record'
    }
    return [pscustomobject]$record
}

function Write-WdWakeOwnerRecord {
    param([string]$Root, [string]$RunId, [string]$Generation, [string]$State, $ChildPid, $ChildStartTicks,
        $BootIdentity = (Get-WdWakePublisherBootIdentity))
    $record = [ordered]@{
        schema = 'wd.wake-publisher-owner.v1'
        fleet_run_id = $RunId
        generation = $Generation
        state = $State
        child_pid = $ChildPid
        child_start_ticks = $ChildStartTicks
        written_utc = [DateTime]::UtcNow.ToString('o')
        boot_identity = $BootIdentity
    }
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes(($record | ConvertTo-Json -Compress -ErrorAction Stop))
    if ($bytes.Length -gt 4096) { throw 'Publisher owner record exceeds its read limit' }
    $path = Join-Path $Root 'wake-publisher-owner.json'
    $temp = Join-Path $Root ('wake-publisher-owner.' + [guid]::NewGuid().ToString('N') + '.tmp')
    $stream = [IO.File]::Open($temp, 'CreateNew', 'Write', 'None')
    try {
        try {
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        if ([IO.File]::Exists($path)) {
            if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point at publisher owner record' }
            [IO.File]::Replace($temp, $path, [System.Management.Automation.Language.NullString]::Value)
        } else {
            [IO.File]::Move($temp, $path)
        }
    } finally { [IO.File]::Delete($temp) }
}

# 'gone', 'present' or 'unknown' for one process number together with a start time. The
# child is matched on the recorded start time; the writer of a state record on having started
# no later than the record was written. Two seconds are allowed in the direction of 'present'.
function Test-WdWakeRetiredProcess {
    param([long]$ProcessId, [DateTime]$Utc, [switch]$Exact)
    $process = $null
    try { $process = [Diagnostics.Process]::GetProcessById([int]$ProcessId) }
    catch [ArgumentException] { return 'gone' }
    catch { return 'unknown' }
    try {
        if ($process.HasExited) { return 'gone' }
        $start = $process.StartTime.ToUniversalTime()
        if ($Exact) {
            if ([Math]::Abs(($start - $Utc).TotalSeconds) -le 2) { return 'present' }
        } elseif ($start -le $Utc.AddSeconds(2)) { return 'present' }
        return 'gone'
    } catch { return 'unknown' }
    finally { $process.Dispose() }
}

function Test-WdWakeRetirementIndexBinding {
    param($State, $Owner)
    foreach ($field in 'schema','fleet_run_id','generation','state') {
        if ((Get-WdWakeOwnerField $State $field) -isnot [string]) { return $false }
    }
    return ($State.schema -ceq 'wd.wake-index-state.v1' -and
        $State.fleet_run_id -ceq $Owner.fleet_run_id -and $State.generation -ceq $Owner.generation)
}

function Get-WdWakeRetirementProof {
    param([string]$Directory, $Record, $CurrentBoot = (Get-WdWakePublisherBootIdentity))
    if ($Record.state -ceq 'retired') { return [pscustomobject]@{Proof='recorded'; Detail=''} }
    $index = Join-Path $Directory 'wake-index'
    $statePath = Join-Path $index 'state.json'
    $state = $null
    $written = $null
    if ([IO.File]::Exists($statePath)) {
        try {
            $state = Read-WdWakePublisherJson $statePath 4096
            $written = [IO.File]::GetLastWriteTimeUtc($statePath)
        } catch { return [pscustomobject]@{Proof=$null; Detail='the previous index state record cannot be read'} }
        $word = Get-WdWakeOwnerField $state 'state'
        if (!(Test-WdWakeRetirementIndexBinding $state $Record)) {
            return [pscustomobject]@{Proof=$null; Detail='the previous index state record is not of the recorded run'}
        }
        if ($word -ceq 'stopped') { return [pscustomobject]@{Proof='stopped'; Detail=''} }
    }
    $recordedBoot = Get-WdWakeOwnerField $Record 'boot_identity'
    if (Test-WdWakePriorBoot $recordedBoot $CurrentBoot) {
        return [pscustomobject]@{Proof='previous_boot'; Detail=''}
    }
    $launched = [IO.File]::Exists((Join-Path $Directory 'wake-publisher.owner'))
    $indexed = [IO.Directory]::Exists($index) -or [IO.File]::Exists($index)
    $receiptPath = Join-Path $Directory 'wake-publisher.bootstrap-end.json'
    $receipted = [IO.File]::Exists($receiptPath) -or [IO.File]::Exists($receiptPath + '.tmp')
    # The child's own word that it never invoked the wrapper. It counts only where a child can
    # have written it and nothing contradicts it: after process creation, with no index folder.
    $receiptDetail = ''
    if ($receipted -and $launched -and !$indexed) {
        $end = $null
        try { $end = Get-WdWakePublisherBootstrapEnd $Directory $Record.fleet_run_id $Record.generation } catch { $end = $null }
        if ($null -eq $end) { $receiptDetail = 'the previous bootstrap receipt cannot be used' }
        elseif ($Record.state -cne 'active') {
            # The launcher never recorded which child it started, so the identity in the
            # receipt is only the writer's own description of itself.
            $receiptDetail = 'the previous run was reserved and its bootstrap receipt has no recorded child to match'
        } elseif ($null -eq $Record.child_pid -or $end.child_pid -ne $Record.child_pid -or
            $end.child_start_ticks -cne [string]$Record.child_start_ticks) {
            $receiptDetail = 'the previous bootstrap receipt is not of the recorded child'
        } else {
            $ended = Test-WdWakeRetiredProcess $end.child_pid ([DateTime]::new([long]$end.child_start_ticks, [DateTimeKind]::Utc)) -Exact
            if ($ended -ceq 'gone') { return [pscustomobject]@{Proof='not_invoked'; Detail=''} }
            return [pscustomobject]@{Proof=$null; Detail="the previous publisher child is $ended"}
        }
    } elseif ($receipted) { $receiptDetail = 'the previous bootstrap receipt contradicts the run directory' }
    if ($Record.state -ceq 'reserved') {
        if (!$launched -and !$indexed -and !$receipted) { return [pscustomobject]@{Proof='never'; Detail=''} }
        if ($receiptDetail) { return [pscustomobject]@{Proof=$null; Detail=$receiptDetail} }
        return [pscustomobject]@{Proof=$null; Detail='the previous run was reserved and its start was not recorded'}
    }
    if ($null -eq $Record.child_pid) {
        return [pscustomobject]@{Proof=$null; Detail='the previous publisher has no recorded child identity'}
    }
    $child = Test-WdWakeRetiredProcess $Record.child_pid ([DateTime]::new([long]$Record.child_start_ticks, [DateTimeKind]::Utc)) -Exact
    if ($child -cne 'gone') { return [pscustomobject]@{Proof=$null; Detail="the previous publisher child is $child"} }
    if ($null -eq $state) {
        if ($receiptDetail) { return [pscustomobject]@{Proof=$null; Detail=$receiptDetail} }
        return [pscustomobject]@{Proof=$null; Detail='the previous child is gone and its publisher left no index state record'}
    }
    $writer = Get-WdWakeOwnerField $state 'publisher_pid'
    if (($writer -isnot [int] -and $writer -isnot [long]) -or $writer -lt 1 -or $writer -gt [int]::MaxValue) {
        return [pscustomobject]@{Proof=$null; Detail='the previous index state record names no publisher'}
    }
    $publisher = Test-WdWakeRetiredProcess $writer $written
    if ($publisher -cne 'gone') { return [pscustomobject]@{Proof=$null; Detail="the previous publisher process is $publisher"} }
    return [pscustomobject]@{Proof='gone'; Detail=''}
}

function New-WdWakeRetirementResult {
    param([string]$State, $Session, [string]$Detail, [string]$PreviousRunId, [string]$Proof)
    return [pscustomobject]@{State=$State; Session=$Session; Detail=$Detail; PreviousRunId=$PreviousRunId; Proof=$Proof}
}

function Test-WdWakeSameOwner {
    param($Left, $Right)
    if ($null -eq $Left -or $null -eq $Right) { return ($null -eq $Left -and $null -eq $Right) }
    $a = Get-WdWakeOwnerField $Left 'fleet_run_id'
    $b = Get-WdWakeOwnerField $Right 'fleet_run_id'
    $c = Get-WdWakeOwnerField $Left 'generation'
    $d = Get-WdWakeOwnerField $Right 'generation'
    return ($a -is [string] -and $b -is [string] -and $c -is [string] -and $d -is [string] -and $a -ceq $b -and $c -ceq $d -and
        (Get-WdWakeOwnerField $Left 'boot_identity') -ceq (Get-WdWakeOwnerField $Right 'boot_identity'))
}

function Test-WdWakeOwnerUnchanged {
    param($Left, $Right)
    return ((Test-WdWakeSameOwner $Left $Right) -and ($null -eq $Left -or
        ($Left.state -ceq $Right.state -and $Left.written_utc -ceq $Right.written_utc -and
        $Left.child_pid -eq $Right.child_pid -and $Left.child_start_ticks -ceq $Right.child_start_ticks)))
}

# Start this run's publisher after the recorded previous one is proven over.
# -ObservedOwner is what Get-WdWakePublisherOwner returned when the caller decided to start,
# $null when it returned nothing.
# State: started (Session is the lifecycle helper's session and the child is recorded),
# retirement_pending (retirement is unproven or the new child's identity is unavailable),
# busy (another launcher is in its transition), or refused (the observed owner, record,
# or run could not be used). An error of Start-WdWakePublisher itself is thrown and the run stays reserved.
function Start-WdWakePublisherAfterRetirement {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$HandshakeRoot,
        [Parameter(Mandatory)][string]$BundleRoot,
        [Parameter(Mandatory)][ValidatePattern('\A[0-9a-fA-F]{64}\z')][string]$ExpectedManifestHash,
        [Parameter(Mandatory)][string]$FleetDirectory,
        [Parameter(Mandatory)][string]$LogPath,
        [Parameter(Mandatory)][AllowNull()]$ObservedOwner,
        [Parameter(Mandatory)][ValidateRange(0,600000)][int]$RetireTimeoutMilliseconds,
        [Parameter(Mandatory)][ValidateRange(0,600000)][int]$LockTimeoutMilliseconds
    )
    Assert-WdWakeRetirementHelper
    $root = Get-WdWakePublisherPath $HandshakeRoot -Directory
    $bundle = Get-WdWakePublisherPath $BundleRoot -Directory
    $directory = Get-WdWakePublisherPath $FleetDirectory -Directory
    $runId = [IO.Path]::GetFileName($directory)
    if (!$runId -or [IO.Path]::GetDirectoryName($directory) -ine $root) {
        throw 'Expected the fleet directory directly under the handshake root'
    }
    $generation = Get-WdWakePublisherGeneration $directory $runId
    $start = @{BundleRoot=$bundle; ExpectedManifestHash=$ExpectedManifestHash; FleetDirectory=$directory; LogPath=$LogPath}
    $lock = Open-WdWakeOwnerLock $root $LockTimeoutMilliseconds
    if ($null -eq $lock) { return New-WdWakeRetirementResult 'busy' $null 'another launcher is changing the publisher owner' }
    try {
        $record = $null
        try { $record = Read-WdWakeOwnerRecord $root }
        catch { return New-WdWakeRetirementResult 'refused' $null ('owner record: ' + $_.Exception.Message) }
        if (!(Test-WdWakeSameOwner $record $ObservedOwner)) {
            return New-WdWakeRetirementResult 'refused' $null 'the publisher owner is not the one this launcher observed'
        }
        $previous = ''
        $proof = ''
        if ($null -ne $record -and $record.fleet_run_id -ieq $runId) {
            # The same run again. A launcher that still owns the child gets its session back
            # from the lifecycle helper; nothing else is ever adopted.
            if ($record.generation -cne $generation) {
                return New-WdWakeRetirementResult 'refused' $null 'the owner record names this run with another generation'
            }
            if ($record.state -ceq 'active') {
                if ($null -eq $record.child_pid) {
                    return New-WdWakeRetirementResult 'retirement_pending' $null 'this run has no recorded publisher child identity'
                }
                try { $session = Start-WdWakePublisher @start }
                catch { return New-WdWakeRetirementResult 'refused' $null 'this run already has a registered publisher; supply a fresh run' }
                return New-WdWakeRetirementResult 'started' $session 'already started by this launcher'
            }
            if ($record.state -cne 'reserved' -or (Get-WdWakeRetirementProof $directory $record).Proof -cne 'never') {
                return New-WdWakeRetirementResult 'refused' $null 'this run was used before; supply a fresh run'
            }
        } elseif ($null -ne $record) {
            $previous = $record.fleet_run_id
            $old = $null
            $currentBoot = Get-WdWakePublisherBootIdentity
            $priorBoot = (Test-WdWakePriorBoot $record.boot_identity $currentBoot) -and
                (Test-WdWakeRetirementOwnerTimestamp $record.written_utc) -and (Test-WdWakeOwnerUnchanged $record $ObservedOwner)
            try {
                $old = Get-WdWakeOwnerRunDirectory $root $previous -AllowMissing:$priorBoot
                if ($null -eq $old) {
                    $proof = 'previous_boot'
                } elseif ($priorBoot -and (Test-WdWakeRetirementEntryAbsent (Join-Path $old 'wake-log-generation.json'))) {
                    # Preserve every surviving identity check. A missing generation is not
                    # itself evidence that the publisher stopped; the old boot is the proof.
                    $fleet = Read-WdWakePublisherJson (Join-Path $old 'wake-fleet.json') 65536
                    if ($fleet.schema -isnot [string] -or $fleet.schema -cne 'wd.wake-fleet.v1' -or
                        $fleet.fleet_run_id -isnot [string] -or $fleet.fleet_run_id -cne $previous) {
                        throw 'its fleet record is not the recorded one'
                    }
                    $index = Join-Path $old 'wake-index'
                    if (!(Test-WdWakeRetirementEntryAbsent $index)) {
                        $index = Get-WdWakePublisherPath $index -Directory
                        $statePath = Join-Path $index 'state.json'
                        if (!(Test-WdWakeRetirementEntryAbsent $statePath)) {
                            $state = Read-WdWakePublisherJson $statePath 4096
                            if (!(Test-WdWakeRetirementIndexBinding $state $record)) {
                                throw 'its index state is not of the recorded run'
                            }
                        }
                    }
                    $proof = 'previous_boot'
                } elseif ((Get-WdWakePublisherGeneration $old $previous) -cne $record.generation) {
                    throw 'its generation is not the recorded one'
                }
            } catch { return New-WdWakeRetirementResult 'refused' $null ('previous run: ' + $_.Exception.Message) $previous }
            if (!$proof -and $record.state -cne 'retired') {
                # The marker first, whatever the proof will be: a previous publisher that is
                # still to look at its run directory then ends by itself.
                try {
                    $manifest = Read-WdWakePublisherJson (Join-Path $bundle 'deployment-manifest.json') 4194304 $ExpectedManifestHash
                    $null = Invoke-WdWakePublisherStopMarker @{
                        Bundle = $bundle
                        LeaseHash = Get-WdWakePublisherPin $manifest 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
                        GuardHash = Get-WdWakePublisherPin $manifest 'tools-bootstrap/tools/wd_wake_guard.ps1'
                        Directory = $old
                        RunId = $previous
                        Generation = $record.generation
                    } -Request
                } catch { return New-WdWakeRetirementResult 'refused' $null ('previous run stop marker: ' + $_.Exception.Message) $previous }
            }
            $clock = [Diagnostics.Stopwatch]::StartNew()
            while (!$proof) {
                $seen = Get-WdWakeRetirementProof $old $record $currentBoot
                if ($seen.Proof) { $proof = $seen.Proof; break }
                $left = $RetireTimeoutMilliseconds - $clock.ElapsedMilliseconds
                if ($left -le 0) {
                    if ($null -eq $record.boot_identity -and (Test-WdWakePublisherBootIdentity $currentBoot)) {
                        # The owner lock is held. Atomically witness this same legacy record;
                        # this observation alone authorizes neither retirement nor a start.
                        $again = Read-WdWakeOwnerRecord $root
                        if (!(Test-WdWakeOwnerUnchanged $again $record)) {
                            return New-WdWakeRetirementResult 'refused' $null 'the publisher owner changed during the handoff' $previous
                        }
                        Write-WdWakeOwnerRecord $root $previous $record.generation $record.state $record.child_pid $record.child_start_ticks $currentBoot
                    }
                    return New-WdWakeRetirementResult 'retirement_pending' $null $seen.Detail $previous
                }
                Start-Sleep -Milliseconds ([Math]::Min(50, $left))
            }
        }
        # Nothing writes the record without the lock. Look once more before the handoff and
        # leave everything as it is when the owner is no longer the one read above.
        $again = $null
        try { $again = Read-WdWakeOwnerRecord $root }
        catch { return New-WdWakeRetirementResult 'refused' $null ('owner record: ' + $_.Exception.Message) $previous }
        if (!(Test-WdWakeOwnerUnchanged $again $record)) {
            return New-WdWakeRetirementResult 'refused' $null 'the publisher owner changed during the handoff' $previous
        }
        Write-WdWakeOwnerRecord $root $runId $generation 'reserved' $null $null
        # A throw leaves the run reserved. Whether a child exists is then decided by the
        # proofs above at the next start, never assumed here.
        $session = Start-WdWakePublisher @start
        $recorded = $false
        try {
            $process = (Get-WdWakePublisherOwnedRun $session).Process
            try {
                $id = $process.Id
                $ticks = [string]$process.StartTime.ToUniversalTime().Ticks
                if ($id -isnot [int] -or $id -lt 1 -or $ticks -cnotmatch '\A[1-9][0-9]{0,17}\z') {
                    throw 'Invalid publisher child identity'
                }
            } catch {
                return New-WdWakeRetirementResult 'retirement_pending' $null 'the new publisher child identity is unavailable; its run remains reserved' $previous
            }
            Write-WdWakeOwnerRecord $root $runId $generation 'active' $id $ticks
            $recorded = $true
        } finally {
            # Ask the unrecorded child to end. The stop attempt does not release the reservation.
            if (!$recorded) {
                try { $null = Stop-WdWakePublisher -Session $session -TimeoutMilliseconds 0 } catch { }
            }
        }
        return New-WdWakeRetirementResult 'started' $session '' $previous $proof
    } finally { $lock.Dispose() }
}

# End the publisher this launcher owns and, when the lifecycle helper reports that its child
# ended in order (exit code 0 with the stop marker set, so the publisher it ran has returned),
# record the run as retired so that the next fleet start has nothing to wait for. Any other
# end is left for the proofs at the next start.
function Close-WdWakePublisherOwner {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$HandshakeRoot,
        [Parameter(Mandatory)]$Session,
        [Parameter(Mandatory)][ValidateRange(0,600000)][int]$TimeoutMilliseconds,
        [Parameter(Mandatory)][ValidateRange(0,600000)][int]$LockTimeoutMilliseconds
    )
    Assert-WdWakeRetirementHelper
    $root = Get-WdWakePublisherPath $HandshakeRoot -Directory
    $run = Get-WdWakePublisherOwnedRun $Session
    $result = Stop-WdWakePublisher -Session $Session -TimeoutMilliseconds $TimeoutMilliseconds
    $recorded = $false
    # Over for certain: the orderly end, or an ended child whose own receipt says that it
    # never invoked the wrapper. Any other exit leaves the record as it is.
    if ($result.State -ceq 'stopped' -or
        ($result.State -ceq 'exited' -and $null -ne (Get-WdWakePublisherNotInvoked $run))) {
        $lock = Open-WdWakeOwnerLock $root $LockTimeoutMilliseconds
        if ($null -ne $lock) {
            try {
                $record = Read-WdWakeOwnerRecord $root
                if ($null -ne $record -and $record.fleet_run_id -ieq $run.RunId -and $record.generation -ceq $run.Generation -and
                    $record.state -cin @('active', 'retired')) {
                    if ($record.state -cne 'retired') {
                        Write-WdWakeOwnerRecord $root $record.fleet_run_id $record.generation 'retired' $record.child_pid $record.child_start_ticks
                    }
                    $recorded = $true
                }
            } catch { $recorded = $false }
            finally { $lock.Dispose() }
        }
    }
    return [pscustomobject]@{State=$result.State; ExitCode=$result.ExitCode; Recorded=$recorded; Publisher=$result}
}

# The owner record as it is read, or nothing when there is none. Throws when it cannot be used.
function Get-WdWakePublisherOwner {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$HandshakeRoot)
    Assert-WdWakeRetirementHelper
    return Read-WdWakeOwnerRecord (Get-WdWakePublisherPath $HandshakeRoot -Directory)
}
