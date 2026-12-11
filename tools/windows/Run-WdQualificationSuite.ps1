#requires -Version 5.1
<#
.SYNOPSIS
    Tracked Windows qualification runner. The historical audit copy stays untouched.

.DESCRIPTION
    Same tuple contract as the 2026-11-15 audit runner: verify the interpreter,
    hook and material bytes, start pytest with redirected output, drain both
    pipes without user-space log buffering (including partial lines under
    python -u), enforce separate finite idle and per-test timeouts with
    owned-only Win32 Job Object process-tree cleanup, support two-tier
    FOCUSED/FULL selection through tools/select_affected_tests.py, then keep
    the historical exit rules.

    File pins are SHA-256 through .NET. They do not call Get-FileHash, so
    powershell.exe can still pin the tuple when it inherited pwsh's PSModulePath.

    The normal caller inherits its owner identity from AGENT_BRIDGE_OWNER_TOKEN
    and the helper directory from WD_BRIDGE_BIN. An isolated fixture may pass
    -OwnerToken, -BridgeBin and -RuntimeRoot. The token is not a command argument
    of the normal caller. The parent keeps its environment for claim renewal.
    Before Start, the child copy drops AGENT_BRIDGE_*, WD_BRIDGE_*,
    WD_PAIRED_WAKE_*, WD_REBOOT_EXPECTED_MANIFEST_HASH and PSModulePath.
    The tuple still supplies PYTEST_ADDOPTS and PYTHONPATH, and the child still
    receives the hook report path.

    While that child is alive, renew only the supplied claim id. The file is the
    one Find-BridgeClaimFile returns; the shared helper has no single-claim
    renew, and this runner does not call the every-claim keepalive. Renewal
    rewrites that claim's heartbeat and expiry from its existing lease_seconds.
    It does not change lease_seconds, does not write a session heartbeat, and
    does not recreate a missing claim. A confirmed exit of this process is
    child_exited. A recycled pid, or a process that disappeared without an exit,
    is child_gone and is not renewed. An unexpected error from the renewal call
    stops renewal and records the exception type only. The same child is then
    still watched under the finite idle/per-test timeouts, drained and waited
    out, and its pytest exit is unchanged. Any other error still aborts through
    the existing cleanup.

.EXAMPLE
    # Normal small-PR focused invocation (1-5 narrow files via git diff against base):
    # Escalates fail-closed to FULL if >5 files, broad/unmapped files, or selector uncertainty.
    .\tools\windows\Run-WdQualificationSuite.ps1 -Phase FOCUSED -RunLabel PR_FOCUSED `
        -TupleFile .\TUPLE.json -ClaimTaskId my-task -OwnerSessionId my-session `
        -ChangedFromGit origin/main -IdleTimeoutSeconds 180 -PerTestTimeoutSeconds 300

.EXAMPLE
    # Explicit narrow file list (also supported via tuple.changed_files / tuple.changed_from_git):
    .\tools\windows\Run-WdQualificationSuite.ps1 -Phase FOCUSED -RunLabel PR_FOCUSED `
        -TupleFile .\TUPLE.json -ClaimTaskId my-task -OwnerSessionId my-session `
        -ChangedFiles 'tools/my_module.py','tests/tools/test_my_module.py'

.EXAMPLE
    # Explicit batch escalation to FULL regardless of changed-file count:
    .\tools\windows\Run-WdQualificationSuite.ps1 -Phase FOCUSED -RunLabel BATCH_FULL `
        -TupleFile .\TUPLE.json -ClaimTaskId my-task -OwnerSessionId my-session `
        -ChangedFromGit origin/main -ExplicitBatch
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
    [string] $OwnerToken = '',
    [string] $RuntimeRoot = '',
    [string] $BridgeBin = '',
    [ValidateRange(1, 60)] [int] $RenewIntervalSeconds = 30,
    [ValidateRange(1, 86400)] [int] $IdleTimeoutSeconds = 180,
    [ValidateRange(1, 86400)] [int] $PerTestTimeoutSeconds = 300,
    [ValidateRange(1, 86400)] [int] $CollectionTimeoutSeconds = 300,
    [string[]] $ChangedFiles = @(),
    [string] $ChangedFromGit = '',
    [switch] $ExplicitBatch,
    [ValidateRange(1, 5)] [int] $MaxFocusedChangedFiles = 5,
    [string] $SelectorPython = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$hasExplicitCollectionTimeout = $PSBoundParameters.ContainsKey('CollectionTimeoutSeconds')

function Get-WdSha256Hex {
    param([Parameter(Mandatory)] [string] $LiteralPath)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = $null
    try {
        $stream = [System.IO.File]::Open(
            $LiteralPath,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite)
        return (([System.BitConverter]::ToString($sha.ComputeHash($stream))) -replace '-', '').ToLowerInvariant()
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
        $sha.Dispose()
    }
}

function Ensure-WdQualNativeHelper {
    if ('WdQualProcessRunner' -as [type]) { return }
    $source = @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public sealed class WdQualPipePump : IDisposable {
    private readonly IntPtr _pipeReadHandle;
    private readonly FileStream _logStream;
    private readonly Thread _thread;
    private readonly object _stateLock = new object();

    private long _lastOutputTicks;
    private long _totalBytes;
    private int _disposed;
    private string _pumpError = "";

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool ReadFile(
        IntPtr hFile,
        byte[] lpBuffer,
        int nNumberOfBytesToRead,
        out int lpNumberOfBytesRead,
        IntPtr lpOverlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr hObject);

    public WdQualPipePump(IntPtr pipeReadHandle, string logPath, long startTicks) {
        _pipeReadHandle = pipeReadHandle;
        _lastOutputTicks = startTicks;
        _logStream = new FileStream(logPath, FileMode.CreateNew, FileAccess.Write, FileShare.ReadWrite, 1, false);
        _thread = new Thread(PumpLoop);
        _thread.IsBackground = true;
        _thread.Start();
    }

    public long LastOutputTicks {
        get { return Interlocked.Read(ref _lastOutputTicks); }
    }

    public long TotalBytes {
        get { return Interlocked.Read(ref _totalBytes); }
    }

    public string PumpError {
        get { lock (_stateLock) { return _pumpError; } }
    }

    public bool Join(int timeoutMs) {
        return _thread.Join(timeoutMs);
    }

    private void PumpLoop() {
        byte[] buf = new byte[1024];
        try {
            while (true) {
                int read = 0;
                bool ok = ReadFile(_pipeReadHandle, buf, buf.Length, out read, IntPtr.Zero);
                if (!ok) {
                    int err = Marshal.GetLastWin32Error();
                    if (err == 109 || err == 6) {
                        break;
                    }
                    lock (_stateLock) {
                        _pumpError = "ReadFile failed with Win32 error " + err.ToString();
                    }
                    break;
                }
                if (read <= 0) {
                    break;
                }
                long nowTicks = Stopwatch.GetTimestamp();
                _logStream.Write(buf, 0, read);
                _logStream.Flush();
                Interlocked.Add(ref _totalBytes, read);
                Interlocked.Exchange(ref _lastOutputTicks, nowTicks);
            }
        } catch (Exception ex) {
            lock (_stateLock) {
                _pumpError = ex.GetType().FullName + ": " + ex.Message;
            }
        } finally {
            try { _logStream.Flush(); } catch { }
        }
    }

    public void Dispose() {
        if (Interlocked.Exchange(ref _disposed, 1) != 0) return;
        try { CloseHandle(_pipeReadHandle); } catch { }
        try { _thread.Join(2000); } catch { }
        try { _logStream.Dispose(); } catch { }
    }
}

public sealed class WdQualProcessRunner : IDisposable {
    private const uint GENERIC_READ = 0x80000000;
    private const uint FILE_SHARE_READ = 0x00000001;
    private const uint FILE_SHARE_WRITE = 0x00000002;
    private const uint OPEN_EXISTING = 3;
    private const uint HANDLE_FLAG_INHERIT = 0x00000001;
    private const uint STARTF_USESTDHANDLES = 0x00000100;
    private const uint CREATE_SUSPENDED = 0x00000004;
    private const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400;
    private const uint CREATE_NO_WINDOW = 0x08000000;
    private const uint WAIT_OBJECT_0 = 0x00000000;
    private const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
    private const int JobObjectBasicAccountingInformation = 1;
    private const int JobObjectAssociateCompletionPortInformation = 7;
    private const int JobObjectExtendedLimitInformation = 9;
    private const uint JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO = 4;
    private const uint JOB_OBJECT_MSG_NEW_PROCESS = 6;
    private static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);

    [StructLayout(LayoutKind.Sequential)]
    private struct SECURITY_ATTRIBUTES {
        public int nLength;
        public IntPtr lpSecurityDescriptor;
        [MarshalAs(UnmanagedType.Bool)]
        public bool bInheritHandle;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct STARTUPINFO {
        public int cb;
        public string lpReserved;
        public string lpDesktop;
        public string lpTitle;
        public int dwX;
        public int dwY;
        public int dwXSize;
        public int dwYSize;
        public int dwXCountChars;
        public int dwYCountChars;
        public int dwFillAttribute;
        public uint dwFlags;
        public short wShowWindow;
        public short cbReserved2;
        public IntPtr lpReserved2;
        public IntPtr hStdInput;
        public IntPtr hStdOutput;
        public IntPtr hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct PROCESS_INFORMATION {
        public IntPtr hProcess;
        public IntPtr hThread;
        public int dwProcessId;
        public int dwThreadId;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_BASIC_LIMIT_INFORMATION {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct IO_COUNTERS {
        public ulong ReadOperationCount;
        public ulong WriteOperationCount;
        public ulong OtherOperationCount;
        public ulong ReadTransferCount;
        public ulong WriteTransferCount;
        public ulong OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_ASSOCIATE_COMPLETION_PORT {
        public IntPtr CompletionKey;
        public IntPtr CompletionPort;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_BASIC_ACCOUNTING_INFORMATION {
        public long TotalUserTime;
        public long TotalKernelTime;
        public long ThisPeriodTotalUserTime;
        public long ThisPeriodTotalKernelTime;
        public uint TotalPageFaultCount;
        public uint TotalProcesses;
        public uint ActiveProcesses;
        public uint TotalTerminatedProcesses;
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern IntPtr CreateFileW(
        string lpFileName,
        uint dwDesiredAccess,
        uint dwShareMode,
        ref SECURITY_ATTRIBUTES lpSecurityAttributes,
        uint dwCreationDisposition,
        uint dwFlagsAndAttributes,
        IntPtr hTemplateFile);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CreatePipe(
        out IntPtr hReadPipe,
        out IntPtr hWritePipe,
        ref SECURITY_ATTRIBUTES lpPipeAttributes,
        uint nSize);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetHandleInformation(IntPtr hObject, uint dwMask, uint dwFlags);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern IntPtr CreateJobObjectW(IntPtr lpJobAttributes, string lpName);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(
        IntPtr hJob,
        int JobObjectInfoClass,
        IntPtr lpJobObjectInfo,
        uint cbJobObjectInfoLength);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool QueryInformationJobObject(
        IntPtr hJob,
        int JobObjectInfoClass,
        IntPtr lpJobObjectInfo,
        uint cbJobObjectInfoLength,
        out uint lpReturnLength);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool TerminateJobObject(IntPtr hJob, uint uExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr CreateIoCompletionPort(
        IntPtr FileHandle,
        IntPtr ExistingCompletionPort,
        UIntPtr CompletionKey,
        uint NumberOfConcurrentThreads);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetQueuedCompletionStatus(
        IntPtr CompletionPort,
        out uint lpNumberOfBytesTransferred,
        out UIntPtr lpCompletionKey,
        out IntPtr lpOverlapped,
        uint dwMilliseconds);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool CreateProcessW(
        string lpApplicationName,
        StringBuilder lpCommandLine,
        IntPtr lpProcessAttributes,
        IntPtr lpThreadAttributes,
        [MarshalAs(UnmanagedType.Bool)] bool bInheritHandles,
        uint dwCreationFlags,
        IntPtr lpEnvironment,
        string lpCurrentDirectory,
        ref STARTUPINFO lpStartupInfo,
        out PROCESS_INFORMATION lpProcessInformation);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint ResumeThread(IntPtr hThread);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetProcessTimes(
        IntPtr hProcess,
        out long lpCreationTime,
        out long lpExitTime,
        out long lpKernelTime,
        out long lpUserTime);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr hObject);

    private IntPtr _hProcess = IntPtr.Zero;
    private IntPtr _hJob = IntPtr.Zero;
    private IntPtr _hIocp = IntPtr.Zero;
    private WdQualPipePump _stdoutPump;
    private WdQualPipePump _stderrPump;
    private int _pid;
    private DateTime _startTimeUtc;
    private long _startTicks;
    private bool _hasExited;
    private int _exitCode = -1;
    private bool _exitCodeCaptured;
    private bool _treeTerminated;
    private volatile bool _sawActiveProcessZero;
    private readonly HashSet<int> _ownedPids = new HashSet<int>();
    private readonly object _pidLock = new object();
    private int _disposed;

    public int Id { get { return _pid; } }
    public DateTime StartTimeUtc { get { return _startTimeUtc; } }
    public long StartTicks { get { return _startTicks; } }
    public long StdoutBytes { get { return _stdoutPump != null ? _stdoutPump.TotalBytes : 0; } }
    public long StderrBytes { get { return _stderrPump != null ? _stderrPump.TotalBytes : 0; } }
    public string StdoutPumpError { get { return _stdoutPump != null ? _stdoutPump.PumpError : ""; } }
    public string StderrPumpError { get { return _stderrPump != null ? _stderrPump.PumpError : ""; } }

    public double IdleElapsedSeconds {
        get {
            long lastOut = _startTicks;
            if (_stdoutPump != null && _stdoutPump.LastOutputTicks > lastOut) lastOut = _stdoutPump.LastOutputTicks;
            if (_stderrPump != null && _stderrPump.LastOutputTicks > lastOut) lastOut = _stderrPump.LastOutputTicks;
            long delta = Stopwatch.GetTimestamp() - lastOut;
            if (delta < 0) delta = 0;
            return (double)delta / (double)Stopwatch.Frequency;
        }
    }

    public bool HasExited {
        get {
            if (_hasExited) return true;
            if (_hProcess == IntPtr.Zero) return true;
            if (WaitForSingleObject(_hProcess, 0) == WAIT_OBJECT_0) {
                CaptureExitCode();
                return true;
            }
            return false;
        }
    }

    public bool ExitCodeCaptured {
        get {
            if (!_hasExited && _hProcess != IntPtr.Zero && WaitForSingleObject(_hProcess, 0) == WAIT_OBJECT_0) {
                CaptureExitCode();
            }
            return _exitCodeCaptured;
        }
    }

    public int ExitCode {
        get {
            if (!_hasExited && _hProcess != IntPtr.Zero && WaitForSingleObject(_hProcess, 0) == WAIT_OBJECT_0) {
                CaptureExitCode();
            }
            return _exitCodeCaptured ? _exitCode : -1;
        }
    }

    private void CaptureExitCode() {
        uint code;
        if (_hProcess != IntPtr.Zero && GetExitCodeProcess(_hProcess, out code)) {
            if (code == 259u) {
                // STILL_ACTIVE (259) means exit status is not resolved; never treat as green 0.
                _exitCode = -1;
                _exitCodeCaptured = false;
                return;
            }
            _exitCode = unchecked((int)code);
            _exitCodeCaptured = true;
            _hasExited = true;
        }
    }

    public bool WaitForExit(int timeoutMs) {
        if (_hasExited) return true;
        if (_hProcess == IntPtr.Zero) return true;
        uint waitMs = timeoutMs < 0 ? 0xFFFFFFFFu : (uint)timeoutMs;
        if (WaitForSingleObject(_hProcess, waitMs) == WAIT_OBJECT_0) {
            CaptureExitCode();
            return true;
        }
        return false;
    }

    private static string BuildEnvBlock(IDictionary<string, string> env) {
        List<string> keys = new List<string>(env.Keys);
        keys.Sort(StringComparer.OrdinalIgnoreCase);
        StringBuilder sb = new StringBuilder(4096);
        for (int i = 0; i < keys.Count; i++) {
            string k = keys[i];
            if (string.IsNullOrEmpty(k)) continue;
            string v = env[k];
            if (v == null) v = "";
            sb.Append(k);
            sb.Append('=');
            sb.Append(v);
            sb.Append('\0');
        }
        sb.Append('\0');
        return sb.ToString();
    }

    public static WdQualProcessRunner StartContained(
        string fileName,
        string arguments,
        string workingDirectory,
        IDictionary<string, string> environment,
        string stdoutPath,
        string stderrPath) {
        WdQualProcessRunner runner = new WdQualProcessRunner();
        IntPtr hNul = IntPtr.Zero;
        IntPtr hOutRead = IntPtr.Zero;
        IntPtr hOutWrite = IntPtr.Zero;
        IntPtr hErrRead = IntPtr.Zero;
        IntPtr hErrWrite = IntPtr.Zero;
        IntPtr hThread = IntPtr.Zero;
        IntPtr envBlockPtr = IntPtr.Zero;

        try {
            SECURITY_ATTRIBUTES saInherit = new SECURITY_ATTRIBUTES();
            saInherit.nLength = Marshal.SizeOf(typeof(SECURITY_ATTRIBUTES));
            saInherit.lpSecurityDescriptor = IntPtr.Zero;
            saInherit.bInheritHandle = true;

            hNul = CreateFileW("NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, ref saInherit, OPEN_EXISTING, 0, IntPtr.Zero);
            if (hNul == IntPtr.Zero || hNul == INVALID_HANDLE_VALUE) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateFileW(NUL) failed");
            }
            if (!CreatePipe(out hOutRead, out hOutWrite, ref saInherit, 0)) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "CreatePipe(stdout) failed");
            }
            if (!SetHandleInformation(hOutRead, HANDLE_FLAG_INHERIT, 0)) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "SetHandleInformation(stdout read) failed");
            }
            if (!CreatePipe(out hErrRead, out hErrWrite, ref saInherit, 0)) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "CreatePipe(stderr) failed");
            }
            if (!SetHandleInformation(hErrRead, HANDLE_FLAG_INHERIT, 0)) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "SetHandleInformation(stderr read) failed");
            }

            runner._hJob = CreateJobObjectW(IntPtr.Zero, null);
            if (runner._hJob == IntPtr.Zero) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateJobObjectW failed");
            }

            JOBOBJECT_EXTENDED_LIMIT_INFORMATION limit = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            limit.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            int limitSize = Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
            IntPtr limitPtr = Marshal.AllocHGlobal(limitSize);
            try {
                Marshal.StructureToPtr(limit, limitPtr, false);
                if (!SetInformationJobObject(runner._hJob, JobObjectExtendedLimitInformation, limitPtr, (uint)limitSize)) {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "SetInformationJobObject(KILL_ON_JOB_CLOSE) failed");
                }
            } finally {
                Marshal.FreeHGlobal(limitPtr);
            }

            runner._hIocp = CreateIoCompletionPort(INVALID_HANDLE_VALUE, IntPtr.Zero, UIntPtr.Zero, 1);
            if (runner._hIocp == IntPtr.Zero) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateIoCompletionPort failed");
            }
            JOBOBJECT_ASSOCIATE_COMPLETION_PORT assoc = new JOBOBJECT_ASSOCIATE_COMPLETION_PORT();
            assoc.CompletionKey = runner._hJob;
            assoc.CompletionPort = runner._hIocp;
            int assocSize = Marshal.SizeOf(typeof(JOBOBJECT_ASSOCIATE_COMPLETION_PORT));
            IntPtr assocPtr = Marshal.AllocHGlobal(assocSize);
            try {
                Marshal.StructureToPtr(assoc, assocPtr, false);
                if (!SetInformationJobObject(runner._hJob, JobObjectAssociateCompletionPortInformation, assocPtr, (uint)assocSize)) {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "SetInformationJobObject(IOCP) failed");
                }
            } finally {
                Marshal.FreeHGlobal(assocPtr);
            }

            string envBlock = BuildEnvBlock(environment);
            envBlockPtr = Marshal.StringToHGlobalUni(envBlock);

            STARTUPINFO si = new STARTUPINFO();
            si.cb = Marshal.SizeOf(typeof(STARTUPINFO));
            si.dwFlags = STARTF_USESTDHANDLES;
            si.hStdInput = hNul;
            si.hStdOutput = hOutWrite;
            si.hStdError = hErrWrite;

            StringBuilder cmdLine = new StringBuilder();
            cmdLine.Append('"');
            cmdLine.Append(fileName);
            cmdLine.Append('"');
            if (!string.IsNullOrEmpty(arguments)) {
                cmdLine.Append(' ');
                cmdLine.Append(arguments);
            }

            PROCESS_INFORMATION pi;
            uint flags = CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT;
            if (!CreateProcessW(fileName, cmdLine, IntPtr.Zero, IntPtr.Zero, true, flags, envBlockPtr, workingDirectory, ref si, out pi)) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateProcessW failed");
            }
            runner._hProcess = pi.hProcess;
            hThread = pi.hThread;
            runner._pid = pi.dwProcessId;
            runner._ownedPids.Add(pi.dwProcessId);

            if (!AssignProcessToJobObject(runner._hJob, runner._hProcess)) {
                int assignErr = Marshal.GetLastWin32Error();
                try { TerminateProcess(runner._hProcess, 1); } catch { }
                throw new Win32Exception(assignErr, "AssignProcessToJobObject failed");
            }

            CloseHandle(hNul); hNul = IntPtr.Zero;
            CloseHandle(hOutWrite); hOutWrite = IntPtr.Zero;
            CloseHandle(hErrWrite); hErrWrite = IntPtr.Zero;

            long creation, exitT, kernelT, userT;
            if (!GetProcessTimes(runner._hProcess, out creation, out exitT, out kernelT, out userT)) {
                runner._startTimeUtc = DateTime.UtcNow;
            } else {
                runner._startTimeUtc = DateTime.FromFileTimeUtc(creation);
            }
            runner._startTicks = Stopwatch.GetTimestamp();

            runner._stdoutPump = new WdQualPipePump(hOutRead, stdoutPath, runner._startTicks);
            hOutRead = IntPtr.Zero;
            runner._stderrPump = new WdQualPipePump(hErrRead, stderrPath, runner._startTicks);
            hErrRead = IntPtr.Zero;

            uint resumeRes = ResumeThread(hThread);
            if (resumeRes == 0xFFFFFFFFu) {
                int resumeErr = Marshal.GetLastWin32Error();
                try { TerminateJobObject(runner._hJob, 1); } catch { }
                throw new Win32Exception(resumeErr, "ResumeThread failed");
            }
            CloseHandle(hThread); hThread = IntPtr.Zero;
            return runner;
        } catch {
            if (hThread != IntPtr.Zero) { try { CloseHandle(hThread); } catch { } }
            if (hNul != IntPtr.Zero && hNul != INVALID_HANDLE_VALUE) { try { CloseHandle(hNul); } catch { } }
            if (hOutWrite != IntPtr.Zero) { try { CloseHandle(hOutWrite); } catch { } }
            if (hErrWrite != IntPtr.Zero) { try { CloseHandle(hErrWrite); } catch { } }
            if (hOutRead != IntPtr.Zero) { try { CloseHandle(hOutRead); } catch { } }
            if (hErrRead != IntPtr.Zero) { try { CloseHandle(hErrRead); } catch { } }
            runner.Dispose();
            throw;
        } finally {
            if (envBlockPtr != IntPtr.Zero) { Marshal.FreeHGlobal(envBlockPtr); }
        }
    }

    public long GetJobCpuTimeMs() {
        if (_hJob == IntPtr.Zero) return 0;
        int size = Marshal.SizeOf(typeof(JOBOBJECT_BASIC_ACCOUNTING_INFORMATION));
        IntPtr ptr = Marshal.AllocHGlobal(size);
        try {
            uint retLen;
            if (!QueryInformationJobObject(_hJob, JobObjectBasicAccountingInformation, ptr, (uint)size, out retLen)) {
                return 0;
            }
            JOBOBJECT_BASIC_ACCOUNTING_INFORMATION info = (JOBOBJECT_BASIC_ACCOUNTING_INFORMATION)Marshal.PtrToStructure(ptr, typeof(JOBOBJECT_BASIC_ACCOUNTING_INFORMATION));
            long total100Ns = info.TotalUserTime + info.TotalKernelTime;
            if (total100Ns < 0) return 0;
            return total100Ns / 10000L;
        } finally {
            Marshal.FreeHGlobal(ptr);
        }
    }

    public uint GetActiveJobProcesses() {
        if (_hJob == IntPtr.Zero) return 0;
        int size = Marshal.SizeOf(typeof(JOBOBJECT_BASIC_ACCOUNTING_INFORMATION));
        IntPtr ptr = Marshal.AllocHGlobal(size);
        try {
            uint retLen;
            if (!QueryInformationJobObject(_hJob, JobObjectBasicAccountingInformation, ptr, (uint)size, out retLen)) {
                return 0;
            }
            JOBOBJECT_BASIC_ACCOUNTING_INFORMATION info = (JOBOBJECT_BASIC_ACCOUNTING_INFORMATION)Marshal.PtrToStructure(ptr, typeof(JOBOBJECT_BASIC_ACCOUNTING_INFORMATION));
            return info.ActiveProcesses;
        } finally {
            Marshal.FreeHGlobal(ptr);
        }
    }

    private void DrainJobMessagesNonBlocking() {
        if (_hIocp == IntPtr.Zero) return;
        while (true) {
            uint msgId;
            UIntPtr key;
            IntPtr overlapped;
            if (!GetQueuedCompletionStatus(_hIocp, out msgId, out key, out overlapped, 0u)) {
                break;
            }
            if (msgId == JOB_OBJECT_MSG_NEW_PROCESS) {
                int newPid = unchecked((int)overlapped.ToInt64());
                if (newPid > 0) {
                    lock (_pidLock) { _ownedPids.Add(newPid); }
                }
            } else if (msgId == JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO) {
                _sawActiveProcessZero = true;
            }
        }
    }

    public bool OwnsProcessId(int candidatePid) {
        if (candidatePid <= 0) return false;
        lock (_pidLock) {
            if (_ownedPids.Contains(candidatePid)) return true;
        }
        DrainJobMessagesNonBlocking();
        lock (_pidLock) {
            return _ownedPids.Contains(candidatePid);
        }
    }

    public bool TerminateOwnedTree(uint exitCode, int drainTimeoutMs) {
        if (_hJob == IntPtr.Zero) return true;
        _treeTerminated = true;
        TerminateJobObject(_hJob, exitCode);
        Stopwatch sw = Stopwatch.StartNew();
        bool drained = false;
        while (sw.ElapsedMilliseconds < drainTimeoutMs) {
            if (_sawActiveProcessZero || GetActiveJobProcesses() == 0) {
                drained = true;
                break;
            }
            int remaining = drainTimeoutMs - (int)sw.ElapsedMilliseconds;
            if (remaining <= 0) break;
            int slice = remaining > 250 ? 250 : remaining;
            uint msgId;
            UIntPtr key;
            IntPtr overlapped;
            if (GetQueuedCompletionStatus(_hIocp, out msgId, out key, out overlapped, (uint)slice)) {
                if (msgId == JOB_OBJECT_MSG_NEW_PROCESS) {
                    int newPid = unchecked((int)overlapped.ToInt64());
                    if (newPid > 0) {
                        lock (_pidLock) { _ownedPids.Add(newPid); }
                    }
                } else if (msgId == JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO) {
                    _sawActiveProcessZero = true;
                    drained = true;
                    break;
                }
            }
        }
        if (!drained && GetActiveJobProcesses() == 0) {
            drained = true;
        }
        if (_hProcess != IntPtr.Zero) {
            WaitForSingleObject(_hProcess, 2000);
            CaptureExitCode();
        }
        DrainPumps(2000);
        return drained;
    }

    public bool DrainAndCleanupAfterExit(int pumpWaitMs, int treeDrainMs) {
        bool outDone = _stdoutPump == null || _stdoutPump.Join(pumpWaitMs);
        bool errDone = _stderrPump == null || _stderrPump.Join(pumpWaitMs);
        uint active = GetActiveJobProcesses();
        if (!outDone || !errDone || active > 0) {
            uint code = _hasExited ? unchecked((uint)_exitCode) : 1u;
            return TerminateOwnedTree(code, treeDrainMs);
        }
        return true;
    }

    private void DrainPumps(int timeoutMs) {
        if (_stdoutPump != null) { _stdoutPump.Join(timeoutMs); }
        if (_stderrPump != null) { _stderrPump.Join(timeoutMs); }
    }

    public void Dispose() {
        if (Interlocked.Exchange(ref _disposed, 1) != 0) return;
        if (_hJob != IntPtr.Zero && !_treeTerminated && GetActiveJobProcesses() > 0) {
            try { TerminateJobObject(_hJob, 1); } catch { }
        }
        if (_stdoutPump != null) { try { _stdoutPump.Dispose(); } catch { } _stdoutPump = null; }
        if (_stderrPump != null) { try { _stderrPump.Dispose(); } catch { } _stderrPump = null; }
        if (_hIocp != IntPtr.Zero) { try { CloseHandle(_hIocp); } catch { } _hIocp = IntPtr.Zero; }
        if (_hJob != IntPtr.Zero) { try { CloseHandle(_hJob); } catch { } _hJob = IntPtr.Zero; }
        if (_hProcess != IntPtr.Zero) { try { CloseHandle(_hProcess); } catch { } _hProcess = IntPtr.Zero; }
    }
}
'@
    Add-Type -TypeDefinition $source -Language CSharp -ErrorAction Stop
}

function New-WdSanitizedChildEnv {
    $envMap = New-Object 'System.Collections.Generic.Dictionary[string,string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($entry in [System.Environment]::GetEnvironmentVariables().GetEnumerator()) {
        $childName = [string]$entry.Key
        $drop = $false
        foreach ($prefix in @('AGENT_BRIDGE_', 'WD_BRIDGE_', 'WD_PAIRED_WAKE_')) {
            if ($childName.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
                $drop = $true
                break
            }
        }
        if (-not $drop) {
            foreach ($exact in @('WD_REBOOT_EXPECTED_MANIFEST_HASH', 'PSModulePath')) {
                if ($childName.Equals($exact, [System.StringComparison]::OrdinalIgnoreCase)) {
                    $drop = $true
                    break
                }
            }
        }
        if (-not $drop) {
            $envMap[$childName] = [string]$entry.Value
        }
    }
    return $envMap
}

function Apply-WdSanitizedEnvToPsi {
    param([Parameter(Mandatory)] [System.Diagnostics.ProcessStartInfo] $Psi)
    $sanitized = New-WdSanitizedChildEnv
    $Psi.EnvironmentVariables.Clear()
    foreach ($kv in $sanitized.GetEnumerator()) {
        $Psi.EnvironmentVariables[$kv.Key] = $kv.Value
    }
}

function Normalize-WdRepoRelativePath {
    param([string] $PathValue)
    if ($null -eq $PathValue) { return '' }
    $p = ($PathValue -replace '\\', '/').Trim()
    while ($p.StartsWith('./', [StringComparison]::Ordinal)) {
        $p = $p.Substring(2)
    }
    return $p
}

function Resolve-WdSelectorPython {
    param(
        [string] $Requested,
        [string] $TuplePython
    )
    if ($Requested) {
        if (Test-Path -LiteralPath $Requested -PathType Leaf) { return $Requested }
        return ''
    }
    if ($TuplePython) {
        $leaf = [IO.Path]::GetFileName($TuplePython).ToLowerInvariant()
        if ($leaf -match '^python(\d+(\.\d+)?)?\.exe$' -or $leaf -eq 'py.exe') {
            if (Test-Path -LiteralPath $TuplePython -PathType Leaf) { return $TuplePython }
        }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { return [string]$cmd.Source }
    return ''
}

function Resolve-WdQualificationTier {
    param(
        [Parameter(Mandatory)] [string] $RequestedPhase,
        [Parameter(Mandatory)] [string] $RepoRoot,
        [Parameter(Mandatory)] [string[]] $TupleTestPaths,
        [string[]] $ChangedFilesList,
        [string] $ChangedFromGitBase,
        [bool] $IsExplicitBatch,
        [int] $MaxFocusedCount,
        [string] $SelectorPythonPath,
        [string] $TuplePythonPath
    )

    $normalizedChanged = New-Object System.Collections.Generic.List[string]
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($item in @($ChangedFilesList)) {
        foreach ($piece in ([string]$item -split ',')) {
            $norm = Normalize-WdRepoRelativePath $piece
            if ($norm -and $seen.Add($norm)) { [void]$normalizedChanged.Add($norm) }
        }
    }
    $hasChangedFiles = $normalizedChanged.Count -gt 0
    $hasGitBase = -not [string]::IsNullOrWhiteSpace($ChangedFromGitBase)

    if ($hasChangedFiles -and $hasGitBase) {
        throw 'Specify either -ChangedFiles or -ChangedFromGit, not both'
    }
    if ($RequestedPhase -ceq 'RED' -and ($hasChangedFiles -or $hasGitBase -or $IsExplicitBatch)) {
        throw 'Tier selection options are not valid for RED phase'
    }

    if ($RequestedPhase -ceq 'RED') {
        return [ordered]@{
            requested_phase            = 'RED'
            effective_phase            = 'RED'
            mode                       = 'red'
            changed_files              = @()
            changed_file_count         = 0
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $false
            selector_full_suite        = $false
            selector_reason            = ''
            escalation_reason          = ''
            effective_test_paths       = @($TupleTestPaths)
        }
    }

    if ($RequestedPhase -ceq 'FULL') {
        if ((@($TupleTestPaths) -join ',') -cne 'tests') {
            throw 'Full suite must target all tests'
        }
        return [ordered]@{
            requested_phase            = 'FULL'
            effective_phase            = 'FULL'
            mode                       = if ($IsExplicitBatch) { 'explicit_batch_full' } else { 'explicit_full' }
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $IsExplicitBatch
            selector_invoked           = $false
            selector_python            = ''
            selector_script_sha256     = ''
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = if ($IsExplicitBatch) { 'explicit_batch' } else { 'explicit_full_phase' }
            effective_test_paths       = @('tests')
        }
    }

    # RequestedPhase -ceq 'FOCUSED'
    if ($IsExplicitBatch) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $true
            selector_invoked           = $false
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = 'explicit_batch'
            effective_test_paths       = @('tests')
        }
    }

    if (-not $hasChangedFiles -and -not $hasGitBase) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FOCUSED'
            mode                       = 'focused_explicit_paths'
            changed_files              = @()
            changed_file_count         = 0
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $false
            selector_full_suite        = $false
            selector_reason            = ''
            escalation_reason          = ''
            effective_test_paths       = @($TupleTestPaths)
        }
    }

    if ($hasGitBase) {
        if ($ChangedFromGitBase.StartsWith('-', [StringComparison]::Ordinal) -or
            $ChangedFromGitBase -notmatch '^[A-Za-z0-9._/@^~-]+$') {
            throw 'Invalid -ChangedFromGit ref'
        }
        $gitCmd = Get-Command git -ErrorAction SilentlyContinue
        if (-not $gitCmd) {
            return [ordered]@{
                requested_phase            = 'FOCUSED'
                effective_phase            = 'FULL'
                mode                       = 'escalated_full'
                changed_files              = @()
                changed_file_count         = 0
                max_focused_changed_files  = $MaxFocusedCount
                explicit_batch             = $false
                selector_invoked           = $false
                selector_full_suite        = $true
                selector_reason            = ''
                escalation_reason          = 'git_unavailable'
                effective_test_paths       = @('tests')
            }
        }
        # Check for uncommitted working-tree changes first: git diff base...HEAD ignores them,
        # so fail-closed escalate to FULL whenever dirty/untracked work exists.
        $statusPsi = New-Object System.Diagnostics.ProcessStartInfo
        $statusPsi.FileName = [string]$gitCmd.Source
        $statusPsi.Arguments = '-C "' + $RepoRoot + '" status --porcelain'
        $statusPsi.UseShellExecute = $false
        $statusPsi.CreateNoWindow = $true
        $statusPsi.RedirectStandardOutput = $true
        $statusPsi.RedirectStandardError = $true
        Apply-WdSanitizedEnvToPsi -Psi $statusPsi
        $statusProc = [System.Diagnostics.Process]::Start($statusPsi)
        $statusOutTask = $statusProc.StandardOutput.ReadToEndAsync()
        $statusErrTask = $statusProc.StandardError.ReadToEndAsync()
        $statusExited = $statusProc.WaitForExit(30000)
        if (-not $statusExited -or -not $statusOutTask.Wait(5000) -or -not $statusErrTask.Wait(5000)) {
            try { $statusProc.Kill() } catch {}
            $statusProc.Dispose()
            return [ordered]@{
                requested_phase            = 'FOCUSED'
                effective_phase            = 'FULL'
                mode                       = 'escalated_full'
                changed_files              = @()
                changed_file_count         = 0
                max_focused_changed_files  = $MaxFocusedCount
                explicit_batch             = $false
                selector_invoked           = $false
                selector_python            = ''
                selector_script_sha256     = ''
                selector_full_suite        = $true
                selector_reason            = ''
                escalation_reason          = 'git_status_timeout'
                effective_test_paths       = @('tests')
            }
        }
        $statusOut = $statusOutTask.Result
        $statusExit = $statusProc.ExitCode
        $statusProc.Dispose()
        if ($statusExit -ne 0 -or -not [string]::IsNullOrWhiteSpace($statusOut)) {
            return [ordered]@{
                requested_phase            = 'FOCUSED'
                effective_phase            = 'FULL'
                mode                       = 'escalated_full'
                changed_files              = @()
                changed_file_count         = 0
                max_focused_changed_files  = $MaxFocusedCount
                explicit_batch             = $false
                selector_invoked           = $false
                selector_python            = ''
                selector_script_sha256     = ''
                selector_full_suite        = $true
                selector_reason            = ''
                escalation_reason          = if ($statusExit -ne 0) { "git_status_failed (exit $statusExit)" } else { 'uncommitted_changes_present' }
                effective_test_paths       = @('tests')
            }
        }

        $gitPsi = New-Object System.Diagnostics.ProcessStartInfo
        $gitPsi.FileName = [string]$gitCmd.Source
        $gitPsi.Arguments = '-C "' + $RepoRoot + '" diff --name-only "' + $ChangedFromGitBase + '...HEAD"'
        $gitPsi.UseShellExecute = $false
        $gitPsi.CreateNoWindow = $true
        $gitPsi.RedirectStandardOutput = $true
        $gitPsi.RedirectStandardError = $true
        Apply-WdSanitizedEnvToPsi -Psi $gitPsi
        $gitProc = [System.Diagnostics.Process]::Start($gitPsi)
        $gitOutTask = $gitProc.StandardOutput.ReadToEndAsync()
        $gitErrTask = $gitProc.StandardError.ReadToEndAsync()
        $gitExited = $gitProc.WaitForExit(30000)
        if (-not $gitExited -or -not $gitOutTask.Wait(5000) -or -not $gitErrTask.Wait(5000)) {
            try { $gitProc.Kill() } catch {}
            $gitProc.Dispose()
            return [ordered]@{
                requested_phase            = 'FOCUSED'
                effective_phase            = 'FULL'
                mode                       = 'escalated_full'
                changed_files              = @()
                changed_file_count         = 0
                max_focused_changed_files  = $MaxFocusedCount
                explicit_batch             = $false
                selector_invoked           = $false
                selector_python            = ''
                selector_script_sha256     = ''
                selector_full_suite        = $true
                selector_reason            = ''
                escalation_reason          = 'git_diff_timeout'
                effective_test_paths       = @('tests')
            }
        }
        $gitOut = $gitOutTask.Result
        $gitExit = $gitProc.ExitCode
        $gitProc.Dispose()
        if ($gitExit -ne 0) {
            return [ordered]@{
                requested_phase            = 'FOCUSED'
                effective_phase            = 'FULL'
                mode                       = 'escalated_full'
                changed_files              = @()
                changed_file_count         = 0
                max_focused_changed_files  = $MaxFocusedCount
                explicit_batch             = $false
                selector_invoked           = $false
                selector_full_suite        = $true
                selector_reason            = ''
                escalation_reason          = "git_diff_failed (exit $gitExit)"
                effective_test_paths       = @('tests')
            }
        }
        foreach ($line in @($gitOut -split "\r?\n")) {
            $norm = Normalize-WdRepoRelativePath $line
            if ($norm -and $seen.Add($norm)) { [void]$normalizedChanged.Add($norm) }
        }
    }

    if ($normalizedChanged.Count -eq 0) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @()
            changed_file_count         = 0
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $false
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = 'no_changed_files'
            effective_test_paths       = @('tests')
        }
    }

    if ($normalizedChanged.Count -gt $MaxFocusedCount) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $false
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = "changed_file_count_exceeded ($($normalizedChanged.Count) > $MaxFocusedCount)"
            effective_test_paths       = @('tests')
        }
    }

    $selectorScript = Join-Path $RepoRoot 'tools\select_affected_tests.py'
    if (-not (Test-Path -LiteralPath $selectorScript -PathType Leaf)) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $false
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = 'selector_script_missing'
            effective_test_paths       = @('tests')
        }
    }

    $resolvedSelPy = Resolve-WdSelectorPython -Requested $SelectorPythonPath -TuplePython $TuplePythonPath
    if (-not $resolvedSelPy) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $false
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = 'selector_python_missing'
            effective_test_paths       = @('tests')
        }
    }

    foreach ($cf in $normalizedChanged) {
        if ($cf.StartsWith('-', [StringComparison]::Ordinal)) {
            return [ordered]@{
                requested_phase            = 'FOCUSED'
                effective_phase            = 'FULL'
                mode                       = 'escalated_full'
                changed_files              = @($normalizedChanged)
                changed_file_count         = $normalizedChanged.Count
                max_focused_changed_files  = $MaxFocusedCount
                explicit_batch             = $false
                selector_invoked           = $false
                selector_full_suite        = $true
                selector_reason            = ''
                escalation_reason          = "unsafe_changed_file_path: $cf"
                effective_test_paths       = @('tests')
            }
        }
    }

    $selectorScriptSha256 = Get-WdSha256Hex -LiteralPath $selectorScript
    $quotedChanged = @($normalizedChanged | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' '
    $selPsi = New-Object System.Diagnostics.ProcessStartInfo
    $selPsi.FileName = $resolvedSelPy
    $selPsi.Arguments = '-B "' + $selectorScript + '" --repo-root "' + $RepoRoot + '" --json --files ' + $quotedChanged
    $selPsi.WorkingDirectory = $RepoRoot
    $selPsi.UseShellExecute = $false
    $selPsi.CreateNoWindow = $true
    $selPsi.RedirectStandardOutput = $true
    $selPsi.RedirectStandardError = $true
    Apply-WdSanitizedEnvToPsi -Psi $selPsi
    $selProc = [System.Diagnostics.Process]::Start($selPsi)
    $selOutTask = $selProc.StandardOutput.ReadToEndAsync()
    $selErrTask = $selProc.StandardError.ReadToEndAsync()
    $selExited = $selProc.WaitForExit(30000)
    if (-not $selExited -or -not $selOutTask.Wait(5000) -or -not $selErrTask.Wait(5000)) {
        try { $selProc.Kill() } catch {}
        $selProc.Dispose()
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $true
            selector_python            = $resolvedSelPy
            selector_script_sha256     = $selectorScriptSha256
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = 'selector_timeout'
            effective_test_paths       = @('tests')
        }
    }
    $selOut = $selOutTask.Result
    $selExit = $selProc.ExitCode
    $selProc.Dispose()
    if ($selExit -ne 0) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $true
            selector_python            = $resolvedSelPy
            selector_script_sha256     = $selectorScriptSha256
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = "selector_exit_nonzero ($selExit)"
            effective_test_paths       = @('tests')
        }
    }

    $selObj = $null
    try {
        $selObj = $selOut | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $true
            selector_python            = $resolvedSelPy
            selector_script_sha256     = $selectorScriptSha256
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = 'selector_invalid_json'
            effective_test_paths       = @('tests')
        }
    }

    $hasFullFlag = $null -ne $selObj -and ($null -ne $selObj.PSObject.Properties['full_suite'])
    $hasTestsList = $null -ne $selObj -and ($null -ne $selObj.PSObject.Properties['tests'])
    if (-not $hasFullFlag -or -not $hasTestsList) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $true
            selector_python            = $resolvedSelPy
            selector_script_sha256     = $selectorScriptSha256
            selector_full_suite        = $true
            selector_reason            = ''
            escalation_reason          = 'selector_missing_fields'
            effective_test_paths       = @('tests')
        }
    }

    $selReason = if ($null -ne $selObj.PSObject.Properties['reason']) { [string]$selObj.reason } else { '' }
    $selectedTests = @($selObj.tests | ForEach-Object { Normalize-WdRepoRelativePath ([string]$_) } | Where-Object { $_ })
    if ([bool]$selObj.full_suite -or $selectedTests.Count -eq 0) {
        return [ordered]@{
            requested_phase            = 'FOCUSED'
            effective_phase            = 'FULL'
            mode                       = 'escalated_full'
            changed_files              = @($normalizedChanged)
            changed_file_count         = $normalizedChanged.Count
            max_focused_changed_files  = $MaxFocusedCount
            explicit_batch             = $false
            selector_invoked           = $true
            selector_python            = $resolvedSelPy
            selector_script_sha256     = $selectorScriptSha256
            selector_full_suite        = $true
            selector_reason            = $selReason
            escalation_reason          = if ($selReason) { "selector_full_suite: $selReason" } else { 'selector_full_suite' }
            effective_test_paths       = @('tests')
        }
    }

    $repoFull = [IO.Path]::GetFullPath($RepoRoot).TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    foreach ($t in $selectedTests) {
        if ([IO.Path]::IsPathRooted($t) -or $t.Split('/') -contains '..') {
            return [ordered]@{
                requested_phase            = 'FOCUSED'
                effective_phase            = 'FULL'
                mode                       = 'escalated_full'
                changed_files              = @($normalizedChanged)
                changed_file_count         = $normalizedChanged.Count
                max_focused_changed_files  = $MaxFocusedCount
                explicit_batch             = $false
                selector_invoked           = $true
                selector_python            = $resolvedSelPy
                selector_script_sha256     = $selectorScriptSha256
                selector_full_suite        = $true
                selector_reason            = $selReason
                escalation_reason          = "invalid_selected_test_path: $t"
                effective_test_paths       = @('tests')
            }
        }
        $candidateFull = [IO.Path]::GetFullPath((Join-Path $RepoRoot $t))
        if (-not $candidateFull.StartsWith($repoFull, [StringComparison]::OrdinalIgnoreCase) -or
            -not (Test-Path -LiteralPath $candidateFull -PathType Leaf)) {
            return [ordered]@{
                requested_phase            = 'FOCUSED'
                effective_phase            = 'FULL'
                mode                       = 'escalated_full'
                changed_files              = @($normalizedChanged)
                changed_file_count         = $normalizedChanged.Count
                max_focused_changed_files  = $MaxFocusedCount
                explicit_batch             = $false
                selector_invoked           = $true
                selector_python            = $resolvedSelPy
                selector_script_sha256     = $selectorScriptSha256
                selector_full_suite        = $true
                selector_reason            = $selReason
                escalation_reason          = "missing_selected_test_path: $t"
                effective_test_paths       = @('tests')
            }
        }
    }

    return [ordered]@{
        requested_phase            = 'FOCUSED'
        effective_phase            = 'FOCUSED'
        mode                       = 'focused'
        changed_files              = @($normalizedChanged)
        changed_file_count         = $normalizedChanged.Count
        max_focused_changed_files  = $MaxFocusedCount
        explicit_batch             = $false
        selector_invoked           = $true
        selector_python            = $resolvedSelPy
        selector_script_sha256     = $selectorScriptSha256
        selector_full_suite        = $false
        selector_reason            = $selReason
        escalation_reason          = ''
        effective_test_paths       = @($selectedTests)
    }
}

$canonicalPhase = @('RED', 'FOCUSED', 'FULL') | Where-Object { $_ -ieq $Phase } | Select-Object -First 1
if (-not $canonicalPhase) { throw 'Unknown phase' }
$Phase = [string]$canonicalPhase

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
$lifecyclePath = Join-Path ([string]$tuple.hook_audit) ($RunLabel.ToLowerInvariant() + '.lifecycle.jsonl')
function Resolve-WdCanonicalLeafPath {
    param([Parameter(Mandatory)] [AllowEmptyString()] [string] $CandidatePath)
    $raw = [string]$CandidatePath
    if (-not $raw) { return '' }
    if ($raw.StartsWith('\\?\', [StringComparison]::Ordinal)) {
        $raw = $raw.Substring(4)
    }
    if (-not [IO.Path]::IsPathRooted($raw)) { return '' }
    if (-not (Test-Path -LiteralPath $raw -PathType Leaf)) { return '' }
    try {
        $item = Get-Item -LiteralPath $raw -Force -ErrorAction Stop
    } catch {
        return ''
    }
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        return ''
    }
    return [IO.Path]::GetFullPath($item.FullName)
}

$rawProgressPluginPath = Join-Path $PSScriptRoot 'wd_qualification_progress.py'
$progressPluginPath = Resolve-WdCanonicalLeafPath -CandidatePath $rawProgressPluginPath
if (-not $progressPluginPath) {
    throw "Lifecycle progress plugin missing or reparse point at $rawProgressPluginPath"
}
$progressPluginSha256 = Get-WdSha256Hex -LiteralPath $progressPluginPath

if ((Test-Path -LiteralPath $metaPath) -or
    (Test-Path -LiteralPath $hookReport) -or
    (Test-Path -LiteralPath $lifecyclePath) -or
    (Test-Path -LiteralPath ([string]$tuple.basetemp))) {
    throw 'Prior invocation requires reconciliation'
}
if ((Get-WdSha256Hex -LiteralPath ([string]$tuple.python)) -cne [string]$tuple.python_sha256) {
    throw 'Interpreter changed'
}
if ((Get-WdSha256Hex -LiteralPath ([string]$tuple.hook_path)) -cne [string]$tuple.hook_sha256) {
    throw 'D15 hook changed'
}

$files = @()
foreach ($relative in @($tuple.material_files)) {
    if (-not $relative) { continue }
    $materialPath = Join-Path $repo ([string]$relative)
    $files += [ordered]@{
        relative = [string]$relative
        bytes    = (Get-Item -LiteralPath $materialPath).Length
        sha256   = (Get-WdSha256Hex -LiteralPath $materialPath)
    }
}
foreach ($file in $files) {
    $expected = $tuple.expected_hashes.PSObject.Properties[$file.relative]
    if ($expected -and $file.sha256 -cne [string]$expected.Value) {
        throw 'Material bytes changed before test'
    }
}

$effectiveChangedFiles = @($ChangedFiles)
$effectiveChangedFromGit = $ChangedFromGit
$effectiveExplicitBatch = [bool]$ExplicitBatch
if ($effectiveChangedFiles.Count -eq 0 -and -not $effectiveChangedFromGit) {
    if ($null -ne $tuple.PSObject.Properties['changed_files'] -and @($tuple.changed_files).Count -gt 0) {
        $effectiveChangedFiles = @($tuple.changed_files | ForEach-Object { [string]$_ })
    }
    if ($null -ne $tuple.PSObject.Properties['changed_from_git'] -and [string]$tuple.changed_from_git) {
        $effectiveChangedFromGit = [string]$tuple.changed_from_git
    }
}
if (-not $effectiveExplicitBatch -and $null -ne $tuple.PSObject.Properties['explicit_batch'] -and [bool]$tuple.explicit_batch) {
    $effectiveExplicitBatch = $true
}

$tier = Resolve-WdQualificationTier `
    -RequestedPhase $Phase `
    -RepoRoot $repo `
    -TupleTestPaths @($tuple.test_paths | ForEach-Object { [string]$_ }) `
    -ChangedFilesList $effectiveChangedFiles `
    -ChangedFromGitBase $effectiveChangedFromGit `
    -IsExplicitBatch $effectiveExplicitBatch `
    -MaxFocusedCount $MaxFocusedChangedFiles `
    -SelectorPythonPath $SelectorPython `
    -TuplePythonPath ([string]$tuple.python)

$effectivePhase = [string]$tier.effective_phase
$effectiveTestPaths = @($tier.effective_test_paths | ForEach-Object { [string]$_ })

if (-not $RuntimeRoot) { $RuntimeRoot = [string]$env:AGENT_BRIDGE_RUNTIME_ROOT }
if (-not $RuntimeRoot) { throw 'RuntimeRoot is required' }
if (-not $BridgeBin) { $BridgeBin = [string]$env:WD_BRIDGE_BIN }
if (-not $BridgeBin) { throw 'WD_BRIDGE_BIN is required' }
if (-not $OwnerToken) { $OwnerToken = [string]$env:AGENT_BRIDGE_OWNER_TOKEN }
if (-not $OwnerToken) { throw 'Owner identity is required' }
$heartbeat = Join-Path $BridgeBin 'ClaimLeaseHeartbeat.ps1'
if (-not (Test-Path -LiteralPath $heartbeat -PathType Leaf)) {
    throw "ClaimLeaseHeartbeat.ps1 not found at $heartbeat"
}
. $heartbeat
$identity = [pscustomobject]@{
    owner_session_id   = $OwnerSessionId
    owner_token_sha256 = (Get-BridgeSha256Hex -Value $OwnerToken)
}

Ensure-WdQualNativeHelper

function Get-WdChildState {
    <# alive, child_exited (this process ended), or child_gone (recycled or lost). #>
    param(
        [Parameter(Mandatory)] [WdQualProcessRunner] $Child,
        [Parameter(Mandatory)] [datetime] $StartUtc
    )
    $exited = $false
    try { $exited = [bool]$Child.HasExited } catch { $exited = $false }
    if (-not $exited) {
        try { $exited = [bool]$Child.WaitForExit(0) } catch { $exited = $false }
    }
    if ($exited) { return 'child_exited' }
    try {
        $live = Get-Process -Id $Child.Id -ErrorAction Stop
    } catch {
        return 'child_gone'
    }
    try {
        if ($live.HasExited) { return 'child_exited' }
        $seen = $live.StartTime.ToUniversalTime()
    } catch {
        return 'child_gone'
    }
    if ([Math]::Abs(($seen - $StartUtc).TotalSeconds) -gt 1) { return 'child_gone' }
    return 'alive'
}

function Update-WdOneClaimLease {
    <# Renew one task id. Does not change lease_seconds or touch another claim. #>
    param(
        [Parameter(Mandatory)] [string] $Root,
        [Parameter(Mandatory)] [string] $TaskId,
        [Parameter(Mandatory)] $Identity,
        [Parameter(Mandatory)] [WdQualProcessRunner] $Child,
        [Parameter(Mandatory)] [datetime] $StartUtc
    )
    $claimsDir = Get-BridgeClaimsDir -Root $Root
    if (-not (Test-Path -LiteralPath $claimsDir -PathType Container)) { return 'missing' }
    $path = Find-BridgeClaimFile -ClaimsDir $claimsDir -TaskId $TaskId
    if (-not $path) { return 'missing' }
    $state = Get-WdChildState -Child $Child -StartUtc $StartUtc
    if ($state -ne 'alive') { return $state }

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
                } else {
                    $lockedState = Get-WdChildState -Child $Child -StartUtc $StartUtc
                    if ($lockedState -ne 'alive') {
                        $result = $lockedState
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

function Read-WdLifecycleLines {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [ref] $Offset,
        [Parameter(Mandatory)] [ref] $Carry
    )
    $lines = New-Object System.Collections.Generic.List[string]
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $lines }
    $fs = $null
    try {
        $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        if ($fs.Length -le [long]$Offset.Value) { return $lines }
        [void]$fs.Seek([long]$Offset.Value, [System.IO.SeekOrigin]::Begin)
        $toRead = [int][Math]::Min([long]65536, ($fs.Length - [long]$Offset.Value))
        $bytes = New-Object byte[] $toRead
        $read = $fs.Read($bytes, 0, $toRead)
        if ($read -le 0) { return $lines }
        $Offset.Value = [long]$Offset.Value + [long]$read
        $chunk = [string]$Carry.Value + [System.Text.Encoding]::UTF8.GetString($bytes, 0, $read)
        $parts = $chunk -split "`n"
        if ($chunk.EndsWith("`n", [StringComparison]::Ordinal)) {
            $Carry.Value = ''
            $limit = $parts.Length - 1
        } else {
            $Carry.Value = $parts[$parts.Length - 1]
            $limit = $parts.Length - 1
        }
        for ($i = 0; $i -lt $limit; $i++) {
            $trimmed = $parts[$i].Trim()
            if ($trimmed) { [void]$lines.Add($trimmed) }
        }
    } catch {
        # Transient read error while writer flushes; next 100ms tick retries.
    } finally {
        if ($null -ne $fs) { $fs.Dispose() }
    }
    return $lines
}

$quotedTests = @($effectiveTestPaths | ForEach-Object { '"' + (Join-Path $repo ([string]$_)) + '"' }) -join ' '
$childFileName = [string]$tuple.python
# Bootstrap the reviewed runner-owned lifecycle plugin by exact absolute path before pytest
# starts so cwd ($repo at sys.path[0]) or repo pyproject.toml pythonpath can never shadow it.
$childArgs = '-B -u "' + $progressPluginPath + '" --wd-bootstrap-pytest -q -p no:cacheprovider -p wd_qualification_progress ' + $quotedTests +
    ' --rootdir "' + $repo + '" --basetemp "' + [string]$tuple.basetemp + '"'

# Build child environment copy via the same sanitizer used for git and selector subprocesses.
$childEnv = New-WdSanitizedChildEnv
$childEnv['PYTEST_ADDOPTS'] = [string]$tuple.pytest_addopts
$childEnv['PYTHONPATH'] = [string]$tuple.pythonpath
$childEnv['PYTHONDONTWRITEBYTECODE'] = '1'
$childEnv['WD_D15_HOOK_REPORT'] = $hookReport
$childEnv['WD_QUAL_LIFECYCLE_LOG'] = $lifecyclePath

$start = [datetime]::UtcNow.ToString('o')
$child = [WdQualProcessRunner]::StartContained(
    $childFileName,
    $childArgs,
    $repo,
    $childEnv,
    $stdoutPath,
    $stderrPath)
$childStart = $child.StartTimeUtc

$renewCount = 0
$renewStop = $null
$renewError = ''
$lastRenewUtc = ''
$timedOut = $false
$timeoutReason = ''
$idleDiagnostic = ''
$quietCpuExtensions = 0
$jobCpuTotalMs = [long]0
$jobCpuDeltaSinceLastOutputMs = [long]0
$activeJobProcessesBeforeCleanup = [uint32]0
$treeCleanupCompleted = $false
$stdoutBytes = [long]0
$stderrBytes = [long]0
$stdoutPumpError = ''
$stderrPumpError = ''
$exitCodeCaptured = $false
$code = -1

$lifecycleOffset = [long]0
$lifecycleCarry = ''
$lifecycleSeen = $false
$lifecycleState = 'startup'
$configureCount = 0
$configurePid = 0
$actualPluginPath = ''
$actualPluginSha256 = ''
$pluginProvenanceVerified = $false
$pluginProvenanceError = 'missing_configure'
$collectionStartTicks = $child.StartTicks
$collectionDurationSeconds = [double]0.0
$collectedItems = 0
$completedItems = 0
$activeNodeId = ''
$lastCompletedNodeId = ''
$timedOutNodeId = ''
$phaseStartTicks = $child.StartTicks
$itemStartTicks = $child.StartTicks

function Invoke-WdLifecycleLine {
    param(
        [Parameter(Mandatory)] [string] $JsonLine,
        [Parameter(Mandatory)] [long] $EventTicks,
        [Parameter(Mandatory)] [double] $TickFrequency,
        [Parameter(Mandatory)] [WdQualProcessRunner] $OwnedRunner
    )
    try {
        $ev = $JsonLine | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return $false
    }
    $evName = if ($null -ne $ev.PSObject.Properties['event']) { [string]$ev.event } else { '' }
    if (-not $evName) { return $false }

    if ($evName -ceq 'configure') {
        $script:configureCount++
        if ($script:configureCount -gt 1) {
            $script:pluginProvenanceVerified = $false
            $script:pluginProvenanceError = 'duplicate_configure'
            $script:lifecycleSeen = $true
            return $false
        }
        if ($script:lifecycleSeen) {
            $script:pluginProvenanceVerified = $false
            $script:pluginProvenanceError = 'configure_not_first'
            return $false
        }
        $script:lifecycleSeen = $true
        $evPid = 0
        $hasPid = ($null -ne $ev.PSObject.Properties['pid']) -and [int]::TryParse([string]$ev.pid, [ref]$evPid)
        $rawPluginFile = if ($null -ne $ev.PSObject.Properties['plugin_file']) { [string]$ev.plugin_file } else { '' }
        $rawPluginSha = if ($null -ne $ev.PSObject.Properties['plugin_sha256']) { [string]$ev.plugin_sha256 } else { '' }
        $resolvedPluginFile = Resolve-WdCanonicalLeafPath -CandidatePath $rawPluginFile
        $script:configurePid = $evPid
        $script:actualPluginPath = if ($resolvedPluginFile) { $resolvedPluginFile } else { $rawPluginFile }
        $script:actualPluginSha256 = $rawPluginSha

        # On Windows, venv\Scripts\python.exe is venvlauncher.exe spawning the real python.exe
        # child inside the owned Win32 Job Object; verify kernel Job Object membership via IOCP.
        if (-not $hasPid -or -not $OwnedRunner.OwnsProcessId($evPid)) {
            $script:pluginProvenanceVerified = $false
            $script:pluginProvenanceError = 'configure_pid_mismatch'
            return $false
        }
        if (-not $resolvedPluginFile -or -not [string]::Equals($resolvedPluginFile, $script:progressPluginPath, [StringComparison]::OrdinalIgnoreCase)) {
            $script:pluginProvenanceVerified = $false
            $script:pluginProvenanceError = 'plugin_path_mismatch'
            return $false
        }
        if (-not $rawPluginSha -or $rawPluginSha -cne $script:progressPluginSha256) {
            $script:pluginProvenanceVerified = $false
            $script:pluginProvenanceError = 'plugin_sha256_mismatch'
            return $false
        }
        $script:pluginProvenanceVerified = $true
        $script:pluginProvenanceError = ''
        return $true
    }

    $script:lifecycleSeen = $true
    if (-not $script:pluginProvenanceVerified) {
        if ($script:configureCount -eq 0 -and $script:pluginProvenanceError -ceq 'missing_configure') {
            $script:pluginProvenanceError = 'configure_not_first'
        }
        return $false
    }

    switch ($evName) {
        'session_start' {
            $script:lifecycleState = 'collecting'
            $script:collectionStartTicks = $EventTicks
            $script:phaseStartTicks = $EventTicks
        }
        'collection_start' {
            $script:lifecycleState = 'collecting'
            $script:collectionStartTicks = $EventTicks
            $script:phaseStartTicks = $EventTicks
        }
        'collection_finish' {
            $script:lifecycleState = 'collected'
            $script:collectionDurationSeconds = [Math]::Round([Math]::Max(0.0, ($EventTicks - $script:collectionStartTicks) / $TickFrequency), 3)
            if ($null -ne $ev.PSObject.Properties['items']) {
                $script:collectedItems = [int]$ev.items
            }
            $script:phaseStartTicks = $EventTicks
        }
        'item_start' {
            $script:lifecycleState = 'item_running'
            $script:activeNodeId = if ($null -ne $ev.PSObject.Properties['nodeid']) { [string]$ev.nodeid } else { '' }
            $script:itemStartTicks = $EventTicks
            $script:phaseStartTicks = $EventTicks
        }
        'item_finish' {
            $script:lifecycleState = 'between_items'
            $script:completedItems++
            $script:lastCompletedNodeId = if ($null -ne $ev.PSObject.Properties['nodeid']) { [string]$ev.nodeid } else { $script:activeNodeId }
            $script:activeNodeId = ''
            $script:phaseStartTicks = $EventTicks
        }
        'session_finish' {
            $script:lifecycleState = 'teardown'
            $script:activeNodeId = ''
            $script:phaseStartTicks = $EventTicks
        }
    }
    return $true
}

try {
    $running = [ordered]@{
        schema                     = 'wd.owned-local-test-run.v1'
        phase                      = $effectivePhase
        requested_phase            = $Phase
        tier_decision              = $tier
        run_label                  = $RunLabel
        started_utc                = $start
        runner_pid                 = $PID
        child_pid                  = $child.Id
        child_process_start_utc    = $childStart.ToString('o')
        runner_sha256              = (Get-WdSha256Hex -LiteralPath $PSCommandPath)
        progress_plugin_path       = $progressPluginPath
        progress_plugin_sha256     = $progressPluginSha256
        lifecycle_log              = $lifecyclePath
        tuple_sha256               = (Get-WdSha256Hex -LiteralPath $tuplePath)
        command                    = @($childFileName, $childArgs)
        cwd                        = $repo
        tuple                      = $TupleFile
        test_paths                 = @($effectiveTestPaths)
        material_files             = $files
        stdout                     = $stdoutPath
        stderr                     = $stderrPath
        hook_report                = $hookReport
        idle_timeout_seconds       = $IdleTimeoutSeconds
        per_test_timeout_seconds   = $PerTestTimeoutSeconds
        collection_timeout_seconds = $CollectionTimeoutSeconds
        status                     = 'RUNNING_NOT_COMPLETION'
        claim_task_id              = $ClaimTaskId
        owner_session_id           = $OwnerSessionId
    }
    [IO.File]::WriteAllText($runningPath, ($running | ConvertTo-Json -Depth 15), (New-Object Text.UTF8Encoding($false)))

    $stopReasons = @('lost_ownership', 'missing', 'no_lease', 'child_gone', 'child_exited')
    $renewActive = $true
    $nextRenew = [datetime]::UtcNow
    $tickFreq = [double][System.Diagnostics.Stopwatch]::Frequency
    $seenOutputBytes = [long]0
    $cpuWindowBaseMs = [long]0
    $cpuWindowSettled = $false
    $lastIdleActivityTicks = $child.StartTicks
    $lastCpuProbeTicks = $child.StartTicks
    $lastCpuProbeMs = [long]0
    while ($true) {
        $nowTicks = [System.Diagnostics.Stopwatch]::GetTimestamp()
        $newLifecycleLines = Read-WdLifecycleLines -Path $lifecyclePath -Offset ([ref]$lifecycleOffset) -Carry ([ref]$lifecycleCarry)
        foreach ($lcLine in $newLifecycleLines) {
            if (Invoke-WdLifecycleLine -JsonLine $lcLine -EventTicks $nowTicks -TickFrequency $tickFreq -OwnedRunner $child) {
                $lastIdleActivityTicks = $nowTicks
            }
        }

        $state = Get-WdChildState -Child $child -StartUtc $childStart
        if ($state -ne 'alive') {
            if (-not $renewStop) { $renewStop = $state }
            break
        }

        $curOutputBytes = $child.StdoutBytes + $child.StderrBytes
        if ($curOutputBytes -ne $seenOutputBytes) {
            $seenOutputBytes = $curOutputBytes
            $curCpu = $child.GetJobCpuTimeMs()
            $cpuWindowBaseMs = $curCpu
            $lastCpuProbeMs = $curCpu
            $lastCpuProbeTicks = $nowTicks
            $lastIdleActivityTicks = $nowTicks
            $cpuWindowSettled = $true
        } elseif (-not $cpuWindowSettled -and (($nowTicks - $child.StartTicks) / $tickFreq) -ge 0.3) {
            # Exclude initial process startup CPU so a hung child sleeping from t=0 reads ~0ms CPU delta.
            $curCpu = $child.GetJobCpuTimeMs()
            $cpuWindowBaseMs = $curCpu
            $lastCpuProbeMs = $curCpu
            $lastCpuProbeTicks = $nowTicks
            $cpuWindowSettled = $true
        } elseif ($cpuWindowSettled -and (($nowTicks - $lastCpuProbeTicks) / $tickFreq) -ge 0.5) {
            # Active CPU work across the owned Job Object is productive, not idle; extend idle clock
            # while leaving per-item and collection limits strictly unmodified.
            $curCpu = $child.GetJobCpuTimeMs()
            $probeDeltaMs = $curCpu - $lastCpuProbeMs
            $lastCpuProbeMs = $curCpu
            $lastCpuProbeTicks = $nowTicks
            if ($probeDeltaMs -ge 50) {
                $lastIdleActivityTicks = $nowTicks
                $quietCpuExtensions++
            }
        }

        $effectiveIdleSeconds = [Math]::Max(0.0, ($nowTicks - $lastIdleActivityTicks) / $tickFreq)
        if ($effectiveIdleSeconds -ge $IdleTimeoutSeconds) {
            $timedOut = $true
            $timeoutReason = 'idle_timeout'
            $timedOutNodeId = $activeNodeId
            $jobCpuTotalMs = $child.GetJobCpuTimeMs()
            $jobCpuDeltaSinceLastOutputMs = [Math]::Max([long]0, $jobCpuTotalMs - $cpuWindowBaseMs)
            $idleDiagnostic = 'blocked_or_hung'
            $activeJobProcessesBeforeCleanup = $child.GetActiveJobProcesses()
            if (-not $renewStop) { $renewStop = 'idle_timeout' }
            $treeCleanupCompleted = $child.TerminateOwnedTree(124, 5000)
            break
        }

        $phaseTimedOut = $false
        $candidateTimeoutReason = ''
        if ($lifecycleState -ceq 'item_running') {
            $itemElapsed = [Math]::Max(0.0, ($nowTicks - $itemStartTicks) / $tickFreq)
            if ($itemElapsed -ge $PerTestTimeoutSeconds) {
                $phaseTimedOut = $true
                $candidateTimeoutReason = 'per_test_timeout'
                $timedOutNodeId = $activeNodeId
            }
        } elseif ($lifecycleState -ceq 'collecting') {
            $collectElapsed = [Math]::Max(0.0, ($nowTicks - $collectionStartTicks) / $tickFreq)
            if ($collectElapsed -ge $CollectionTimeoutSeconds) {
                $phaseTimedOut = $true
                $candidateTimeoutReason = 'collection_timeout'
            }
        } elseif ($lifecycleState -ceq 'startup') {
            $startupBound = if ($hasExplicitCollectionTimeout) { $CollectionTimeoutSeconds } else { $PerTestTimeoutSeconds }
            $startupElapsed = [Math]::Max(0.0, ($nowTicks - $child.StartTicks) / $tickFreq)
            if ($startupElapsed -ge $startupBound) {
                $phaseTimedOut = $true
                $candidateTimeoutReason = if ($hasExplicitCollectionTimeout) { 'startup_timeout' } else { 'per_test_timeout' }
            }
        } else {
            # collected / between_items / teardown: still bounded finitely by PerTestTimeoutSeconds.
            $betweenElapsed = [Math]::Max(0.0, ($nowTicks - $phaseStartTicks) / $tickFreq)
            if ($betweenElapsed -ge $PerTestTimeoutSeconds) {
                $phaseTimedOut = $true
                $candidateTimeoutReason = 'per_test_timeout'
            }
        }

        if ($phaseTimedOut) {
            $timedOut = $true
            $timeoutReason = $candidateTimeoutReason
            $jobCpuTotalMs = $child.GetJobCpuTimeMs()
            $jobCpuDeltaSinceLastOutputMs = [Math]::Max([long]0, $jobCpuTotalMs - $cpuWindowBaseMs)
            $idleDiagnostic = if ($quietCpuExtensions -gt 0 -or $jobCpuDeltaSinceLastOutputMs -ge 100) {
                'cpu_active_no_test_progress'
            } else {
                'blocked_or_hung_no_test_progress'
            }
            $activeJobProcessesBeforeCleanup = $child.GetActiveJobProcesses()
            if (-not $renewStop) { $renewStop = $timeoutReason }
            $treeCleanupCompleted = $child.TerminateOwnedTree(124, 5000)
            break
        }
        if ($renewActive -and [datetime]::UtcNow -ge $nextRenew) {
            try {
                $outcome = Update-WdOneClaimLease -Root $RuntimeRoot -TaskId $ClaimTaskId -Identity $identity `
                    -Child $child -StartUtc $childStart
            } catch {
                $renewStop = 'renew_error'
                $renewError = [string]$_.Exception.GetType().FullName
                $renewActive = $false
                $outcome = ''
            }
            if ($outcome -eq 'renewed') {
                $renewCount++
                $lastRenewUtc = (Get-Date).ToUniversalTime().ToString('o')
            } elseif ($outcome -and ($stopReasons -contains $outcome)) {
                $renewStop = $outcome
                $renewActive = $false
                if ($outcome -eq 'child_exited' -or $outcome -eq 'child_gone') {
                    break
                }
            }
            $nextRenew = [datetime]::UtcNow.AddSeconds($RenewIntervalSeconds)
        }
        try {
            if ($child.WaitForExit(100)) {
                if (-not $renewStop) { $renewStop = 'child_exited' }
                break
            }
        } catch {
            $failed = Get-WdChildState -Child $child -StartUtc $childStart
            if (-not $renewStop) { $renewStop = if ($failed -eq 'alive') { 'child_gone' } else { $failed } }
            break
        }
    }
    if (-not $renewStop) { $renewStop = 'child_exited' }
    if (-not $timedOut) {
        if (-not $child.HasExited) {
            [void]$child.WaitForExit(5000)
        }
        $jobCpuTotalMs = $child.GetJobCpuTimeMs()
        $jobCpuDeltaSinceLastOutputMs = [Math]::Max([long]0, $jobCpuTotalMs - $cpuWindowBaseMs)
        $activeJobProcessesBeforeCleanup = $child.GetActiveJobProcesses()
        $treeCleanupCompleted = $child.DrainAndCleanupAfterExit(2000, 5000)
    }
    # Drain any final lifecycle lines written right as the child exited.
    $finalLcTicks = [System.Diagnostics.Stopwatch]::GetTimestamp()
    foreach ($lcLine in (Read-WdLifecycleLines -Path $lifecyclePath -Offset ([ref]$lifecycleOffset) -Carry ([ref]$lifecycleCarry))) {
        [void](Invoke-WdLifecycleLine -JsonLine $lcLine -EventTicks $finalLcTicks -TickFrequency $tickFreq -OwnedRunner $child)
    }
    if ($pluginProvenanceVerified) {
        $postPluginPath = Resolve-WdCanonicalLeafPath -CandidatePath $progressPluginPath
        if (-not $postPluginPath -or -not [string]::Equals($postPluginPath, $progressPluginPath, [StringComparison]::OrdinalIgnoreCase) -or
            (Get-WdSha256Hex -LiteralPath $postPluginPath) -cne $progressPluginSha256) {
            $pluginProvenanceVerified = $false
            $pluginProvenanceError = 'plugin_modified_during_run'
        }
    }
    $stdoutBytes = $child.StdoutBytes
    $stderrBytes = $child.StderrBytes
    $stdoutPumpError = [string]$child.StdoutPumpError
    $stderrPumpError = [string]$child.StderrPumpError
    $exitCodeCaptured = [bool]$child.ExitCodeCaptured
    $code = $child.ExitCode
    if ($timedOut -and ($code -eq 0 -or -not $exitCodeCaptured)) {
        $code = 124
    } elseif (-not $exitCodeCaptured -or $code -eq 259) {
        $code = -1
    }
} finally {
    if ($null -ne $child) { $child.Dispose() }
}

$stdout = if (Test-Path -LiteralPath $stdoutPath -PathType Leaf) { [IO.File]::ReadAllText($stdoutPath) } else { '' }
$stderr = if (Test-Path -LiteralPath $stderrPath -PathType Leaf) { [IO.File]::ReadAllText($stderrPath) } else { '' }
$end = [datetime]::UtcNow.ToString('o')
$utf8 = New-Object Text.UTF8Encoding($false)
$summary = @()
if (Test-Path -LiteralPath $hookReport -PathType Leaf) {
    $summary = @(Get-Content -LiteralPath $hookReport | ForEach-Object { $_ | ConvertFrom-Json } |
        Where-Object { $_.kind -ceq 'summary' })
}
$metadata = [ordered]@{
    phase                    = $effectivePhase
    requested_phase          = $Phase
    tier_decision            = $tier
    started_utc              = $start
    ended_utc                = $end
    exit_code                = $code
    timed_out                           = $timedOut
    timeout_reason                      = $timeoutReason
    idle_diagnostic                     = $idleDiagnostic
    quiet_cpu_extensions                = $quietCpuExtensions
    idle_timeout_seconds                = $IdleTimeoutSeconds
    per_test_timeout_seconds            = $PerTestTimeoutSeconds
    collection_timeout_seconds          = $CollectionTimeoutSeconds
    progress_plugin_path                = $progressPluginPath
    progress_plugin_sha256              = $progressPluginSha256
    actual_plugin_path                  = $actualPluginPath
    actual_plugin_sha256                = $actualPluginSha256
    configure_pid                       = $configurePid
    plugin_provenance_verified          = $pluginProvenanceVerified
    plugin_provenance_error             = $pluginProvenanceError
    lifecycle_log                       = $lifecyclePath
    lifecycle_seen                      = $lifecycleSeen
    lifecycle_state                     = $lifecycleState
    collected_items                     = $collectedItems
    completed_items                     = $completedItems
    collection_duration_seconds         = $collectionDurationSeconds
    active_nodeid                       = $activeNodeId
    last_completed_nodeid               = $lastCompletedNodeId
    timed_out_nodeid                    = $timedOutNodeId
    job_cpu_total_ms                    = $jobCpuTotalMs
    job_cpu_delta_since_last_output_ms  = $jobCpuDeltaSinceLastOutputMs
    active_job_processes_before_cleanup = $activeJobProcessesBeforeCleanup
    stdout_bytes                        = $stdoutBytes
    stderr_bytes                        = $stderrBytes
    stdout_pump_error                   = $stdoutPumpError
    stderr_pump_error                   = $stderrPumpError
    exit_code_captured                  = $exitCodeCaptured
    tree_cleanup_completed              = $treeCleanupCompleted
    command                  = @($childFileName, $childArgs)
    cwd                      = $repo
    head                     = [string]$tuple.head
    test_paths               = @($effectiveTestPaths)
    tuple                    = $TupleFile
    pytest_addopts           = [string]$tuple.pytest_addopts
    pythonpath               = [string]$tuple.pythonpath
    hook_path                = [string]$tuple.hook_path
    hook_sha256              = [string]$tuple.hook_sha256
    hook_report              = $hookReport
    hook_summary             = $summary
    material_files           = $files
    stdout                   = $stdoutPath
    stderr                   = $stderrPath
    claim_task_id            = $ClaimTaskId
    owner_session_id         = $OwnerSessionId
    renew_count              = $renewCount
    renew_stop               = $renewStop
    renew_error              = $renewError
    last_renew_utc           = $lastRenewUtc
}
[IO.File]::WriteAllText($metaPath, ($metadata | ConvertTo-Json -Depth 15), $utf8)
($stdout -split "\r?\n" | Select-Object -Last 18) -join [Environment]::NewLine
$stderr
[ordered]@{
    phase                    = $effectivePhase
    requested_phase          = $Phase
    tier_mode                = [string]$tier.mode
    escalation_reason        = [string]$tier.escalation_reason
    exit_code                           = $code
    timed_out                           = $timedOut
    timeout_reason                      = $timeoutReason
    timed_out_nodeid                    = $timedOutNodeId
    plugin_provenance_verified          = $pluginProvenanceVerified
    plugin_provenance_error             = $pluginProvenanceError
    lifecycle_seen                      = $lifecycleSeen
    lifecycle_state                     = $lifecycleState
    collected_items                     = $collectedItems
    completed_items                     = $completedItems
    idle_diagnostic                     = $idleDiagnostic
    quiet_cpu_extensions                = $quietCpuExtensions
    job_cpu_total_ms                    = $jobCpuTotalMs
    job_cpu_delta_since_last_output_ms  = $jobCpuDeltaSinceLastOutputMs
    active_job_processes_before_cleanup = $activeJobProcessesBeforeCleanup
    tree_cleanup_completed              = $treeCleanupCompleted
    started_utc              = $start
    ended_utc                = $end
    hook_summary             = $summary
    meta                     = $metaPath
    renew_count              = $renewCount
    renew_stop               = $renewStop
    renew_error              = $renewError
    claim_task_id            = $ClaimTaskId
    owner_session_id         = $OwnerSessionId
} | ConvertTo-Json -Depth 8 -Compress
if ($timedOut) {
    throw "Qualification run timed out ($timeoutReason)"
}
if ($stdoutPumpError -or $stderrPumpError) {
    throw "Log pipe pump error: stdout='$stdoutPumpError' stderr='$stderrPumpError'"
}
if (-not $exitCodeCaptured) {
    throw 'Child exit code was not captured (STILL_ACTIVE or unknown); not GREEN'
}
if (-not $pluginProvenanceVerified) {
    throw "Lifecycle plugin provenance unverified ($pluginProvenanceError): not SUT evidence"
}
if ($summary.Count -ne 1 -or $summary[0].refused -ne 0) {
    throw 'Hook refusal or missing summary: not SUT evidence'
}
if ($effectivePhase -ceq 'RED') {
    if ($code -ne 1 -or $stdout -notmatch '\d+ failed') { throw 'Expected RED missing' }
} elseif ($code -ne 0) {
    throw 'Tests failed; not GREEN'
}
