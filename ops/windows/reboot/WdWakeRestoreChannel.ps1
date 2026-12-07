#requires -Version 5.1
# A paired restore sends one bounded frame from the elevated Apply child: the
# SHA-256 digest of the supervised watcher context, then the generation, fleet and
# context record bytes. The Limited parent checks them against its own run, writes
# them with ordinary rights into its fixed run directory, and signals the
# authorized indexed or canonical route. The child does not write these records.
function Initialize-WdWakeRestorePipeType {
    if (-not ('WdWakeRestore.Peer' -as [type])) {
        Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
using System;
using System.ComponentModel;
using System.IO.Pipes;
using Microsoft.Win32.SafeHandles;
namespace WdWakeRestore {
    public static class Peer {
        [DllImport("kernel32.dll", SetLastError=true)]
        public static extern bool GetNamedPipeClientProcessId(SafePipeHandle pipe, out uint pid);
        [DllImport("kernel32.dll", SetLastError=true)]
        public static extern bool GetNamedPipeServerProcessId(SafePipeHandle pipe, out uint pid);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        private static extern SafePipeHandle CreateNamedPipe(string name, uint openMode, uint pipeMode,
            uint instances, uint outBuffer, uint inBuffer, uint timeout, IntPtr security);
        public static NamedPipeServerStream OpenLocalServer(string name) {
            const uint Duplex = 3, FirstInstance = 0x80000, Overlapped = 0x40000000, RejectRemote = 8;
            var handle = CreateNamedPipe(@"\\.\pipe\" + name, Duplex | FirstInstance | Overlapped,
                RejectRemote, 1, 4096, 4096, 0, IntPtr.Zero);
            if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
            try { return new NamedPipeServerStream(PipeDirection.InOut, true, false, handle); }
            catch { handle.Dispose(); throw; }
        }
    }
}
'@
    }
}

function Assert-WdWakeRestorePeer {
    param([IO.Pipes.PipeStream] $Pipe, [int] $ProcessId, [switch] $Client)
    Initialize-WdWakeRestorePipeType
    [uint32]$actualId = 0
    if ($Client) {
        if (-not [WdWakeRestore.Peer]::GetNamedPipeClientProcessId($Pipe.SafePipeHandle, [ref]$actualId) -or
            $actualId -ne $ProcessId) { throw 'Restore channel has an unexpected client process' }
    } elseif (-not [WdWakeRestore.Peer]::GetNamedPipeServerProcessId($Pipe.SafePipeHandle, [ref]$actualId) -or
        $actualId -ne $ProcessId) { throw 'Restore channel has an unexpected server process' }
}

function Get-WdWakeRestoreRecordLimits {
    # Generation, fleet and context, the same limits the record readers use.
    return @(4096, 65536, 65536)
}

function Assert-WdWakeRestoreDirectory {
    param([Parameter(Mandatory)][string] $Path, [switch] $AllowMissing)
    for ($dir = [IO.DirectoryInfo]::new($Path); $null -ne $dir; $dir = $dir.Parent) {
        if (-not $dir.Exists) {
            if (!$AllowMissing -or [IO.File]::Exists($dir.FullName)) { throw "Restore run directory is absent: $($dir.FullName)" }
            continue
        }
        if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Restore run directory is aliased: $($dir.FullName)" }
    }
}

function Initialize-WdWakeNativeLocks {
    # Called by the Limited parent with its independently hash-verified native fleet roster.
    # Elevated readers only open an existing lane lock, including on canonical recovery.
    param([Parameter(Mandatory)] $Fleet)
    if (!$Fleet.lanes -or @($Fleet.lanes).Count -gt 32) { throw 'Expected a bounded native fleet roster' }
    foreach ($lane in $Fleet.lanes) {
        if ($lane.worktree -isnot [string] -or ![IO.Path]::IsPathRooted($lane.worktree)) { throw 'Invalid native lane worktree' }
        $directory = Join-Path ([IO.Path]::GetFullPath($lane.worktree)) '.codex-audit'
        Assert-WdWakeRestoreDirectory $directory
        $lockPath = Join-Path $directory 'wake-waiter.lock'
        try { $attributes = [IO.File]::GetAttributes($lockPath) }
        catch [IO.FileNotFoundException] {
            $stream = $null
            try {
                $stream = [IO.File]::Open($lockPath, 'CreateNew', 'Write', 'None')
            } catch [IO.IOException] {
                if (![IO.File]::Exists($lockPath)) { throw }
            }
            if ($null -ne $stream) {
                try { $stream.WriteByte(87); $stream.Flush($true) } finally { $stream.Dispose() }
            }
            $attributes = [IO.File]::GetAttributes($lockPath)
        }
        if ($attributes -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
            throw 'Native wake lock must be an ordinary file'
        }
    }
}

function Write-WdWakeRestoreRecords {
    # Runs in the Limited parent. The destination comes from the parent's own run,
    # never from the frame, and every check passes before the first write.
    param([Parameter(Mandatory)][string] $FleetDirectory,
        [Parameter(Mandatory)][ValidatePattern('\A[A-Za-z0-9._-]{1,128}\z')][string] $FleetRunId,
        [Parameter(Mandatory)][ValidatePattern('\A[0-9A-Fa-f]{64}\z')][string] $ContextSha256,
        [Parameter(Mandatory)][byte[]] $LogGenerationRecord,
        [Parameter(Mandatory)][byte[]] $FleetRecord,
        [Parameter(Mandatory)][byte[]] $WatcherContext)
    if ($FleetDirectory -notmatch '\A[A-Za-z]:[\\/]') { throw 'Restore records need an absolute run directory' }
    $directory = [IO.Path]::GetFullPath($FleetDirectory).TrimEnd('\')
    if ([IO.Path]::GetFileName($directory) -cne $FleetRunId) { throw 'Restore run directory belongs to another run' }
    $records = @(
        @{Name='wake-log-generation.json'; Bytes=$LogGenerationRecord},
        @{Name='wake-fleet.json'; Bytes=$FleetRecord},
        @{Name='wake-supervised-watchers.json'; Bytes=$WatcherContext})
    $limits = Get-WdWakeRestoreRecordLimits
    for ($i = 0; $i -lt $records.Count; $i++) {
        if ($records[$i].Bytes.Length -lt 1 -or $records[$i].Bytes.Length -gt $limits[$i]) {
            throw "Restore record has an invalid length: $($records[$i].Name)"
        }
    }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = { param([byte[]] $Bytes) [BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '') }
        if ((& $digest $WatcherContext) -ine $ContextSha256) {
            throw 'Restore context does not match the external anchor digest'
        }
        $utf8 = [Text.UTF8Encoding]::new($false, $true)
        $generationText = $utf8.GetString($LogGenerationRecord)
        if ($generationText -cnotmatch '\A\{"generation":"([0-9a-f]{32})"\}\z') {
            throw 'Restore log generation record is not canonical'
        }
        $generation = $Matches[1]
        $fleet = ConvertFrom-Json -InputObject $utf8.GetString($FleetRecord) -ErrorAction Stop
        $context = ConvertFrom-Json -InputObject $utf8.GetString($WatcherContext) -ErrorAction Stop
        $fleetPin = $context.PSObject.Properties['fleet_record_sha256']
        if ($fleet.schema -cne 'wd.wake-fleet.v1' -or $fleet.fleet_run_id -cne $FleetRunId -or
            $context.schema -cne 'wd.supervised-wake.v1' -or $context.fleet_run_id -cne $FleetRunId -or
            $context.fleet_directory -isnot [string] -or $context.fleet_directory -ine $directory -or
            $context.log_generation -cne $generation -or $null -eq $fleetPin -or
            $fleetPin.Value -isnot [string] -or $fleetPin.Value -ine (& $digest $FleetRecord)) {
            throw 'Restore context does not match the selected fleet run and log generation'
        }
        Assert-WdWakeRestoreDirectory -Path $directory -AllowMissing
        [void][IO.Directory]::CreateDirectory($directory)
        Assert-WdWakeRestoreDirectory -Path $directory
        foreach ($record in $records) {
            $path = Join-Path $directory $record.Name
            $temp = Join-Path $directory ([IO.Path]::GetRandomFileName())
            $stream = [IO.File]::Open($temp, 'CreateNew', 'Write', 'None')
            try {
                try { $stream.Write($record.Bytes, 0, $record.Bytes.Length); $stream.Flush($true) }
                finally { $stream.Dispose() }
                # A retry of the same run may find identical bytes; anything else refuses below.
                try { [IO.File]::Move($temp, $path) }
                catch [IO.IOException] {
                    if (($_.Exception.GetBaseException().HResult -band 65535) -notin 80,183) { throw }
                }
            } finally { [IO.File]::Delete($temp) }
            if ([IO.File]::GetAttributes($path) -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
                throw "Expected an ordinary restore record: $($record.Name)"
            }
            $installed = [IO.File]::Open($path, 'Open', 'Read', 'Read')
            try {
                if ($installed.Length -ne $record.Bytes.Length -or
                    [BitConverter]::ToString($sha.ComputeHash($installed)).Replace('-', '') -cne (& $digest $record.Bytes)) {
                    throw "This run already has a different $($record.Name)"
                }
            } finally { $installed.Dispose() }
        }
    } finally { $sha.Dispose() }
}

function New-WdWakeRestoreChannel {
    Initialize-WdWakeRestorePipeType
    $name = 'wd-wake-restore-' + [guid]::NewGuid().ToString('N')
    $pipe = [WdWakeRestore.Peer]::OpenLocalServer($name)
    [pscustomobject]@{Name=$name; Pipe=$pipe; Received=$false}
}

function Read-WdWakeRestoreFrame {
    param([IO.Pipes.PipeStream] $Pipe, [int] $Length, [Diagnostics.Stopwatch] $Clock, [int] $TimeoutMilliseconds)
    $bytes = [byte[]]::new($Length)
    $offset = 0
    while ($offset -lt $Length) {
        $read = $Pipe.ReadAsync($bytes, $offset, $Length - $offset)
        if (-not $read.Wait([int][Math]::Max(0L, $TimeoutMilliseconds - $Clock.ElapsedMilliseconds))) {
            throw 'Restore channel read timed out'
        }
        if ($read.Result -eq 0) { throw 'Restore peer closed an incomplete frame' }
        $offset += $read.Result
    }
    return ,$bytes
}

function Receive-WdWakeRestoreContext {
    param([Parameter(Mandatory)] $Channel, [Parameter(Mandatory)][int] $ChildProcessId,
        [Parameter(Mandatory)][string] $FleetDirectory, [Parameter(Mandatory)][string] $FleetRunId,
        [ValidateRange(1,600000)][int] $TimeoutMilliseconds = 90000)
    $clock = [Diagnostics.Stopwatch]::StartNew()
    if (-not $Channel.Pipe.IsConnected -and -not $Channel.Pipe.WaitForConnectionAsync().Wait($TimeoutMilliseconds)) {
        throw 'Restore channel connection timed out'
    }
    Assert-WdWakeRestorePeer -Pipe $Channel.Pipe -ProcessId $ChildProcessId -Client
    $digest = Read-WdWakeRestoreFrame $Channel.Pipe 32 $clock $TimeoutMilliseconds
    $header = Read-WdWakeRestoreFrame $Channel.Pipe 12 $clock $TimeoutMilliseconds
    $limits = Get-WdWakeRestoreRecordLimits
    $records = @(for ($i = 0; $i -lt 3; $i++) {
        $length = [BitConverter]::ToUInt32($header, 4 * $i)
        if ($length -lt 1 -or $length -gt $limits[$i]) { throw 'Restore channel frame has an invalid record length' }
        ,(Read-WdWakeRestoreFrame $Channel.Pipe ([int]$length) $clock $TimeoutMilliseconds)
    })
    $hash = [BitConverter]::ToString($digest).Replace('-', '')
    Write-WdWakeRestoreRecords -FleetDirectory $FleetDirectory -FleetRunId $FleetRunId -ContextSha256 $hash `
        -LogGenerationRecord $records[0] -FleetRecord $records[1] -WatcherContext $records[2]
    $Channel.Received = $true
    return $hash
}

function Receive-WdWakeRestoreChildContext {
    param([Parameter(Mandatory)] $Channel, [Parameter(Mandatory)][Diagnostics.Process] $Child,
        [Parameter(Mandatory)][string] $FleetDirectory, [Parameter(Mandatory)][string] $FleetRunId,
        [ValidateRange(1,600000)][int] $TimeoutMilliseconds = 90000)
    # Preflight runs before Apply can connect. Observe its exit independently so
    # a failed preflight can report its original exit code and transcript.
    $connection = $Channel.Pipe.WaitForConnectionAsync()
    while (-not $connection.Wait(250)) {
        if ($Child.HasExited) { return }
    }
    Receive-WdWakeRestoreContext -Channel $Channel -ChildProcessId $Child.Id -FleetDirectory $FleetDirectory `
        -FleetRunId $FleetRunId -TimeoutMilliseconds $TimeoutMilliseconds
}

function Confirm-WdWakeRestoreReady {
    param([Parameter(Mandatory)] $Channel, [switch] $CanonicalWake)
    if (!$Channel.Received) { throw 'Receive the verified restore context before confirming readiness' }
    $Channel.Pipe.WriteByte($(if ($CanonicalWake) { 3 } else { 1 }))
    $Channel.Pipe.Flush()
    $Channel.Received = $false
}

function Write-WdWakeCanonicalRoute {
    param([Parameter(Mandatory)][string] $FleetDirectory,
        [Parameter(Mandatory)][ValidatePattern('\A[A-Za-z0-9._-]{1,128}\z')][string] $FleetRunId,
        [Parameter(Mandatory)][ValidatePattern('\A[0-9a-f]{32}\z')][string] $LogGeneration,
        [Parameter(Mandatory)][ValidateSet('operator_selected','publisher_busy','retirement_pending','publication_timeout','readiness_lost','coverage_failed','publisher_exited')][string] $Reason,
        [ValidateSet('canonical','mixed')][string] $Route = 'canonical')
    $directory = [IO.Path]::GetFullPath($FleetDirectory)
    if ([IO.Path]::GetFileName($directory) -cne $FleetRunId) { throw 'Routing status belongs to another run' }
    if ($Route -ceq 'mixed' -and $Reason -cnotin @('readiness_lost','coverage_failed','publisher_exited')) {
        throw 'Mixed routing requires a failure after the native launch'
    }
    Assert-WdWakeRestoreDirectory -Path $directory
    $status = [ordered]@{schema='wd.wake-routing.v1'; fleet_run_id=$FleetRunId; log_generation=$LogGeneration
        route=$Route; reason=$Reason}
    $bytes = [Text.Encoding]::UTF8.GetBytes(($status | ConvertTo-Json -Compress))
    $temp = Join-Path $directory ([IO.Path]::GetRandomFileName())
    $stream = [IO.File]::Open($temp, 'CreateNew', 'Write', 'None')
    try {
        try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) }
        finally { $stream.Dispose() }
        [IO.File]::Move($temp, (Join-Path $directory 'wake-routing.json'))
    } finally { [IO.File]::Delete($temp) }
}

function Send-WdWakeRestoreContext {
    param([Parameter(Mandatory)][ValidatePattern('^wd-wake-restore-[0-9a-f]{32}$')][string] $Name,
        [Parameter(Mandatory)][int] $ParentProcessId,
        [Parameter(Mandatory)][ValidatePattern('\A[0-9A-Fa-f]{64}\z')][string] $ContextSha256,
        [Parameter(Mandatory)][byte[]] $LogGenerationRecord,
        [Parameter(Mandatory)][byte[]] $FleetRecord,
        [Parameter(Mandatory)][byte[]] $WatcherContext,
        [ValidateRange(1,600000)][int] $TimeoutMilliseconds = 90000,
        [ValidateRange(1,900000)][int] $ReadyFrameTimeoutMilliseconds = $TimeoutMilliseconds,
        [switch] $ReturnRoute)
    $records = @(,$LogGenerationRecord) + @(,$FleetRecord) + @(,$WatcherContext)
    $limits = Get-WdWakeRestoreRecordLimits
    for ($i = 0; $i -lt 3; $i++) {
        if ($records[$i].Length -lt 1 -or $records[$i].Length -gt $limits[$i]) { throw 'Restore record exceeds its frame limit' }
    }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $pipe = [IO.Pipes.NamedPipeClientStream]::new('.', $Name, [IO.Pipes.PipeDirection]::InOut,
        [IO.Pipes.PipeOptions]::Asynchronous, [Security.Principal.TokenImpersonationLevel]::Anonymous)
    try {
        $pipe.Connect($TimeoutMilliseconds)
        Assert-WdWakeRestorePeer -Pipe $pipe -ProcessId $ParentProcessId
        $digest = [byte[]]::new(32)
        for ($i = 0; $i -lt $digest.Length; $i++) {
            $digest[$i] = [Convert]::ToByte($ContextSha256.Substring(2 * $i, 2), 16)
        }
        $pipe.Write($digest, 0, $digest.Length)
        foreach ($record in $records) { $pipe.Write([BitConverter]::GetBytes([uint32]$record.Length), 0, 4) }
        foreach ($record in $records) { $pipe.Write($record, 0, $record.Length) }
        $pipe.Flush()
        if ($PSBoundParameters.ContainsKey('ReadyFrameTimeoutMilliseconds')) { $clock.Restart() }
        $ready = Read-WdWakeRestoreFrame $pipe 1 $clock $ReadyFrameTimeoutMilliseconds
        if ($ready[0] -eq 1) {
            if ($ReturnRoute) { return 'indexed' }
        } elseif ($ready[0] -eq 3 -and $ReturnRoute) {
            return 'canonical'
        } else { throw 'Restore peer supplied an invalid readiness byte' }
    } finally { $pipe.Dispose() }
}
