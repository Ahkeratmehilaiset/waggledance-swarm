#requires -Version 5.1
# A paired restore sends one SHA-256 digest from the Apply child. The Limited
# parent acknowledges it only after its publisher reports the matching run ready.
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
        [ValidateRange(1,600000)][int] $TimeoutMilliseconds = 90000)
    $clock = [Diagnostics.Stopwatch]::StartNew()
    if (-not $Channel.Pipe.IsConnected -and -not $Channel.Pipe.WaitForConnectionAsync().Wait($TimeoutMilliseconds)) {
        throw 'Restore channel connection timed out'
    }
    Assert-WdWakeRestorePeer -Pipe $Channel.Pipe -ProcessId $ChildProcessId -Client
    $digest = Read-WdWakeRestoreFrame $Channel.Pipe 32 $clock $TimeoutMilliseconds
    $Channel.Received = $true
    return [BitConverter]::ToString($digest).Replace('-', '')
}

function Receive-WdWakeRestoreChildContext {
    param([Parameter(Mandatory)] $Channel, [Parameter(Mandatory)][Diagnostics.Process] $Child,
        [ValidateRange(1,600000)][int] $TimeoutMilliseconds = 90000)
    # Preflight runs before Apply can connect. Observe its exit independently so
    # a failed preflight can report its original exit code and transcript.
    $connection = $Channel.Pipe.WaitForConnectionAsync()
    while (-not $connection.Wait(250)) {
        if ($Child.HasExited) { return }
    }
    Receive-WdWakeRestoreContext -Channel $Channel -ChildProcessId $Child.Id -TimeoutMilliseconds $TimeoutMilliseconds
}

function Confirm-WdWakeRestoreReady {
    param([Parameter(Mandatory)] $Channel)
    if (!$Channel.Received) { throw 'Receive the verified restore context before confirming readiness' }
    $Channel.Pipe.WriteByte(1)
    $Channel.Pipe.Flush()
    $Channel.Received = $false
}

function Send-WdWakeRestoreContext {
    param([Parameter(Mandatory)][ValidatePattern('^wd-wake-restore-[0-9a-f]{32}$')][string] $Name,
        [Parameter(Mandatory)][int] $ParentProcessId,
        [Parameter(Mandatory)][ValidatePattern('\A[0-9A-Fa-f]{64}\z')][string] $ContextSha256,
        [ValidateRange(1,600000)][int] $TimeoutMilliseconds = 90000)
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
        $pipe.Flush()
        $ready = Read-WdWakeRestoreFrame $pipe 1 $clock $TimeoutMilliseconds
        if ($ready[0] -ne 1) {throw 'Restore peer supplied an invalid readiness byte'}
    } finally { $pipe.Dispose() }
}
