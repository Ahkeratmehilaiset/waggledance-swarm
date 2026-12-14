#requires -Version 5.1
# SPDX-License-Identifier: BUSL-1.1
# Private, offline runtime for the Windows capacity observer. The caller pins
# this helper before dot-sourcing it and anchors the result in its manifest.

function Assert-WdPythonOrdinaryPath([string]$Path) {
    if ($Path -notmatch '^[A-Za-z]:[\\/]' -or $Path.Substring(2).Contains(':')) { throw 'Local Python path required' }
    $current = [IO.Path]::GetFullPath($Path)
    while ($current) {
        if ([IO.File]::GetAttributes($current) -band [IO.FileAttributes]::ReparsePoint) {
            throw 'Python path contains a reparse point'
        }
        $current = [IO.Path]::GetDirectoryName($current)
    }
}

function Get-WdPythonHash($InputData) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        if ($InputData -is [byte[]]) { $hash = $sha.ComputeHash($InputData) }
        else {
            $stream = [IO.File]::OpenRead([string]$InputData)
            try { $hash = $sha.ComputeHash($stream) } finally { $stream.Dispose() }
        }
        return [BitConverter]::ToString($hash).Replace('-', '')
    } finally { $sha.Dispose() }
}

function Get-WdCapacityPythonRuntimePlan {
    param([Parameter(Mandatory)][string]$PythonExecutable)
    Assert-WdPythonOrdinaryPath $PythonExecutable
    $root = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($PythonExecutable))
    $version = [Diagnostics.FileVersionInfo]::GetVersionInfo($PythonExecutable)
    if ([IO.Path]::GetFileName($PythonExecutable) -ine 'python.exe' -or
        $version.CompanyName -cne 'Python Software Foundation' -or $version.FileMajorPart -ne 3 -or
        $version.FileMinorPart -notin @(11, 12, 13, 14)) { throw 'Standard Windows CPython 3.11-3.14 installation required' }
    $stem = 'python3' + $version.FileMinorPart
    foreach ($override in @('pyvenv.cfg', 'python._pth', "$stem._pth")) {
        if ([IO.File]::Exists((Join-Path $root $override))) { throw 'Custom Python installations are unsupported' }
    }
    $sources = [ordered]@{}
    foreach ($name in @('python.exe', "$stem.dll", 'python3.dll', 'vcruntime140.dll', 'LICENSE.txt')) {
        $sources[$name] = Join-Path $root $name
    }
    if ([IO.File]::Exists((Join-Path $root 'vcruntime140_1.dll'))) {
        $sources['vcruntime140_1.dll'] = Join-Path $root 'vcruntime140_1.dll'
    }
    $dllRoot = Join-Path $root 'DLLs'
    foreach ($name in ('_asyncio.pyd _bz2.pyd _ctypes.pyd _hashlib.pyd _lzma.pyd _overlapped.pyd _socket.pyd _sqlite3.pyd _ssl.pyd select.pyd sqlite3.dll' -split ' ')) {
        $sources[$name] = Join-Path $dllRoot $name
    }
    foreach ($name in ('_queue.pyd _uuid.pyd _decimal.pyd _multiprocessing.pyd _wmi.pyd _zoneinfo.pyd unicodedata.pyd zlib1.dll libcrypto-1_1.dll libcrypto-1_1-x64.dll libcrypto-3.dll libcrypto-3-x64.dll libffi-8.dll libffi-7.dll libssl-1_1.dll libssl-1_1-x64.dll libssl-3.dll libssl-3-x64.dll' -split ' ')) {
        $candidate = Join-Path $dllRoot $name
        if ([IO.File]::Exists($candidate)) { $sources[$name] = $candidate }
    }
    $files = [ordered]@{}
    foreach ($name in $sources.Keys) {
        Assert-WdPythonOrdinaryPath $sources[$name]
        $files[$name] = Get-WdPythonHash $sources[$name]
    }

    # List module names explicitly so user packages, caches, startup hooks and
    # unrelated files placed inside a distribution never enter the archive.
    # Several modules moved between ordinary modules and packages in 3.13.
    $modules = [ordered]@{
        '' = '__future__ _collections_abc _colorize _compat_pickle _compression _opcode_metadata _py_abc _pydatetime _pydecimal _strptime _threading_local _weakrefset abc annotationlib argparse ast base64 bisect bz2 calendar codecs contextlib contextvars copy copyreg dataclasses datetime decimal dis enum fnmatch functools genericpath gettext glob gzip hashlib heapq inspect io ipaddress keyword linecache locale lzma ntpath numbers opcode operator os pathlib pickle posixpath pprint queue quopri random reprlib selectors shutil signal socket ssl stat string struct subprocess tempfile textwrap threading token tokenize traceback types typing uuid warnings weakref zipfile zipimport'
        'asyncio' = '__init__ base_events base_futures base_subprocess base_tasks constants coroutines events exceptions format_helpers futures locks log mixins proactor_events protocols queues runners selector_events sslproto staggered streams subprocess taskgroups tasks threads timeouts transports trsock windows_events windows_utils'
        'collections' = '__init__ abc'
        'compression' = '__init__ _common bz2 gzip lzma zlib'
        'concurrent' = '__init__'
        'concurrent/futures' = '__init__ _base thread process'
        'concurrent/interpreters' = '__init__ _queues'
        'concurrent/futures/interpreter' = '__init__'
        'ctypes' = '__init__ _endian wintypes'
        'email' = '__init__ _encoded_words _header_value_parser _parseaddr _policybase base64mime charset contentmanager encoders errors feedparser generator header headerregistry iterators message parser policy quoprimime utils'
        'encodings' = '__init__ aliases ascii charmap cp437 cp720 cp737 cp775 cp850 cp852 cp855 cp857 cp858 cp860 cp861 cp862 cp863 cp864 cp865 cp866 cp869 cp874 cp932 cp949 cp950 cp1250 cp1251 cp1252 cp1253 cp1254 cp1255 cp1256 cp1257 cp1258 gbk gb18030 idna latin_1 mbcs oem punycode unicode_escape utf_8 utf_8_sig utf_16 utf_16_be utf_16_le utf_32 utf_32_be utf_32_le'
        'importlib' = '__init__ _abc _bootstrap _bootstrap_external abc machinery readers util'
        'importlib/metadata' = '__init__ _adapters _collections _functools _itertools _meta _text'
        'importlib/resources' = '__init__ _adapters _common _functional _itertools abc readers simple'
        'json' = '__init__ decoder encoder scanner'
        'logging' = '__init__'
        'multiprocessing' = '__init__ connection context popen_spawn_win32 process queues reduction spawn synchronize util'
        'pathlib' = '__init__ _abc _local _os'
        'pathlib/types' = '__init__'
        're' = '__init__ _casefix _compiler _constants _parser'
        'sqlite3' = '__init__ dbapi2 dump'
        'tomllib' = '__init__ _parser _re _types'
        'urllib' = '__init__ parse'
    }
    if ($version.FileMinorPart -eq 14) {
        # Windows codec registration and asyncio imports changed in 3.14.
        $modules['encodings'] += ' _win_cp_codecs'
        $modules[''] += ' _py_warnings codeop'
        $modules['asyncio'] += ' graph'
        $modules['string'] = '__init__'
        $modules['sysconfig'] = '__init__'
        # Path.as_uri() uses urllib.request when building the SQLite read URI.
        $modules['urllib'] += ' request error response'
        $modules['http'] = '__init__ client'
        # 3.14 lays out every ctypes Structure in ctypes._layout. ctypes.wintypes and
        # the Gemini job containment define Structures, so they fail without it.
        $modules['ctypes'] += ' _layout'
    }
    $lib = Join-Path $root 'Lib'
    Assert-WdPythonOrdinaryPath $lib
    Add-Type -AssemblyName System.IO.Compression
    $buffer = New-Object IO.MemoryStream
    try {
        $zip = [IO.Compression.ZipArchive]::new($buffer, [IO.Compression.ZipArchiveMode]::Create, $true)
        try {
            foreach ($package in $modules.Keys) {
                $directory = if ($package) { Join-Path $lib $package } else { $lib }
                if (-not [IO.Directory]::Exists($directory)) { continue }
                Assert-WdPythonOrdinaryPath $directory
                foreach ($module in ($modules[$package] -split ' ')) {
                    $relative = if ($package) { "$package/$module.py" } else { "$module.py" }
                    $file = [IO.Path]::Combine($directory, "$module.py")
                    if (-not [IO.File]::Exists($file)) { continue }
                    if ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point in Python stdlib' }
                    $entry = $zip.CreateEntry($relative, [IO.Compression.CompressionLevel]::NoCompression)
                    $entry.LastWriteTime = [DateTimeOffset]::new(2000,1,1,0,0,0,[TimeSpan]::Zero)
                    $inputStream = [IO.File]::OpenRead($file)
                    try {
                        $outputStream = $entry.Open()
                        try { $inputStream.CopyTo($outputStream) } finally { $outputStream.Dispose() }
                    } finally { $inputStream.Dispose() }
                }
            }
        } finally { $zip.Dispose() }
        $generated = [ordered]@{}
        $generated["$stem.zip"] = $buffer.ToArray()
    } finally { $buffer.Dispose() }
    $generated["$stem._pth"] = [Text.Encoding]::ASCII.GetBytes("$stem.zip`n.`n..\tools`n")
    foreach ($name in $generated.Keys) { $files[$name] = Get-WdPythonHash $generated[$name] }
    $identity = foreach ($name in $files.Keys) { "$name=$($files[$name])" }
    [pscustomobject]@{
        Digest = Get-WdPythonHash ([Text.Encoding]::ASCII.GetBytes(($identity -join "`n")))
        Files = $files
        Sources = $sources
        Generated = $generated
    }
}

function Get-WdPythonPinMap($Object) {
    if ($Object -is [Collections.IDictionary]) { return $Object }
    $pins = @{}
    foreach ($property in $Object.PSObject.Properties) { $pins.Add($property.Name, $property.Value) }
    return $pins
}

function Assert-WdPythonDirectory([string]$Directory, $Pins) {
    Assert-WdPythonOrdinaryPath $Directory
    $entries = [IO.Directory]::GetFileSystemEntries($Directory)
    if ($entries.Length -ne $Pins.Count) { throw 'Unexpected Python import directory contents' }
    foreach ($entry in $entries) {
        $name = [IO.Path]::GetFileName($entry)
        $attributes = [IO.File]::GetAttributes($entry)
        if (($attributes -band ([IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint)) -or
            -not $Pins.Contains($name) -or $Pins[$name] -notmatch '^[a-fA-F0-9]{64}$' -or
            (Get-WdPythonHash $entry) -ine $Pins[$name]) { throw 'Python runtime or import directory integrity mismatch' }
    }
}

function Assert-WdCapacityPythonRuntime {
    param([Parameter(Mandatory)][string]$Release, [Parameter(Mandatory)]$Files, [Parameter(Mandatory)]$ObserverFiles)
    $pins = Get-WdPythonPinMap $Files
    if (-not $pins.Contains('python.exe')) { throw 'Missing private Python executable pin' }
    Assert-WdPythonDirectory (Join-Path $Release 'python') $pins
    $observerPins = Get-WdPythonPinMap $ObserverFiles
    $toolPins = @{}
    foreach ($name in $observerPins.Keys) {
        if ($name -match '^tools[\\/]([^\\/]+\.py)$') { $toolPins.Add($Matches[1], $observerPins[$name]) }
    }
    Assert-WdPythonDirectory (Join-Path $Release 'tools') $toolPins
}

function Test-WdPythonBootstrap([string]$Directory) {
    # Validate optional/version-specific stdlib layout and DLL dependencies while
    # the runtime is still unpublished. The release's tools are verified separately.
    # ctypes.wintypes and one Structure cover the imports of the Gemini job
    # containment (3.14 imports ctypes._layout for the first Structure).
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = Join-Path $Directory 'python.exe'
    $start.WorkingDirectory = $Directory
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.EnvironmentVariables.Clear()
    $system = [Environment]::SystemDirectory
    $start.EnvironmentVariables['SystemRoot'] = [IO.Path]::GetDirectoryName($system)
    $start.EnvironmentVariables['PATH'] = $system
    $start.Arguments = '-E -s -S -B -c "import argparse,asyncio,ctypes,dataclasses,hashlib,json,msvcrt,pathlib,sqlite3,ssl,subprocess,tomllib,uuid; from ctypes import wintypes; import sys; assert sys.flags.isolated and sys.flags.no_site and len(sys.path)==2; assert pathlib.Path.cwd().as_uri().startswith(''file:///''); assert sqlite3.connect('':memory:'').execute(''select 1'').fetchone()==(1,); assert ctypes.sizeof(wintypes.RECT)==16 and ctypes.sizeof(type(''S'',(ctypes.Structure,),{''_fields_'':[(''a'',wintypes.DWORD),(''b'',wintypes.HANDLE)]}))==2*ctypes.sizeof(wintypes.HANDLE)"'
    $start.RedirectStandardError = $true
    $failure = 'Private Python failed its isolated stdlib and SQLite self-check'
    # Only causes Windows reports for an over-long path get the length hint: process start
    # errors 206 (file name too long) and 267 (invalid directory), exit 0xC0000106
    # (name too long) and a DLL load refused because the file name is too long.
    $tooLong = '; the ' + $Directory.Length + '-character runtime directory is too long for this Windows host, use a shorter install root'
    try { $process = [Diagnostics.Process]::Start($start) } catch {
        $inner = $_.Exception.InnerException
        $code = if ($inner -is [ComponentModel.Win32Exception]) { $inner.NativeErrorCode } else { 0 }
        throw ($failure + ' (process start failed: ' + $_.Exception.Message + ')' + $(if ($code -in 206, 267) { $tooLong } else { '' }))
    }
    try {
        $errors = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(15000)) {
            # Kill only requests termination (and throws if the child exited meanwhile).
            # Confirm, bounded, that the child is gone before the caller removes the stage
            # it runs from; otherwise its own image lock replaces this failure.
            try { $process.Kill() } catch { }
            if (-not $process.WaitForExit(10000)) { throw 'Private Python self-check timed out and had not exited 10 s after Kill' }
            throw 'Private Python self-check timed out'
        }
        if ($process.ExitCode -ne 0) {
            $text = if ($errors.Wait(5000)) { $errors.Result } else { '' }
            $last = @($text -split "`r?`n" | Where-Object { $_ -match 'Error' } | Select-Object -Last 1) -join ''
            if ($last.Length -gt 300) { $last = $last.Substring(0, 300) }
            $reason = ' (exit 0x' + $process.ExitCode.ToString('X8') + $(if ($last) { ': ' + $last.Trim() } else { '' }) + ')'
            $long = $process.ExitCode -eq -1073741562 -or $text -match 'filename or extension is too long'
            throw ($failure + $reason + $(if ($long) { $tooLong } else { '' }))
        }
    } finally { $process.Dispose() }
}

function Remove-WdPythonStage([string]$Stage, $Names) {
    # Delete the files the installer wrote (each one, even after a failure), then the
    # empty stage. Nothing else is touched. Returns what stays and why; nothing if gone.
    try { Assert-WdPythonOrdinaryPath $Stage } catch { return "was left untouched ($($_.Exception.Message))" }
    $kept = @()
    $reason = $null
    foreach ($name in $Names) {
        try { [IO.File]::Delete((Join-Path $Stage $name)) }
        catch {
            $kept += $name
            if ($null -eq $reason) {
                $problem = $_.Exception
                if ($null -ne $problem.InnerException) { $problem = $problem.InnerException }
                $reason = $problem.Message
            }
        }
    }
    if ($kept.Count -gt 0) { return "keeps $($kept -join ', ') ($reason)" }
    try { [IO.Directory]::Delete($Stage) }
    catch {
        $problem = $_.Exception
        if ($null -ne $problem.InnerException) { $problem = $problem.InnerException }
        return "could not be removed ($($problem.Message))"
    }
}

function Get-WdPythonStageCandidate([int]$Length) {
    $random = ''
    while ($random.Length -lt $Length) { $random += [guid]::NewGuid().ToString('N') }
    return '.' + $random.Substring(0, $Length)
}

function New-WdPythonStage([string]$Release, [string]$PublishedRelease) {
    # The self-check proves the runtime at the path length it is used from: the stage
    # directory gets exactly the length of the published python directory (at least
    # the six characters of "python"), so it is never deeper than needed. A short
    # random name is owned exclusively through a sibling lock file created with
    # CreateNew and deleted on close; an existing directory of that name is never reused.
    $length = [Math]::Max((Join-Path $PublishedRelease 'python').Length - $Release.Length - 2, 5)
    for ($attempt = 0; $attempt -lt 32; $attempt++) {
        $name = Get-WdPythonStageCandidate $length
        $lock = $null
        try {
            $lock = [IO.FileStream]::new((Join-Path $Release ($name + '.lock')), [IO.FileMode]::CreateNew,
                [IO.FileAccess]::ReadWrite, [IO.FileShare]::None, 1, [IO.FileOptions]::DeleteOnClose)
        } catch [IO.IOException] { continue }
        $stage = Join-Path $Release $name
        if ([IO.Directory]::Exists($stage) -or [IO.File]::Exists($stage)) { $lock.Dispose(); continue }
        try {
            [void][IO.Directory]::CreateDirectory($stage)
            if ([IO.Directory]::GetFileSystemEntries($stage).Length) { throw 'Private Python stage directory is not empty' }
        } catch { $lock.Dispose(); throw }
        return [pscustomobject]@{ Path = $stage; Lock = $lock }
    }
    throw 'Could not reserve a private Python stage directory'
}

function Install-WdCapacityPythonRuntime {
    param([Parameter(Mandatory)]$Plan, [Parameter(Mandatory)][string]$Release, [string]$PublishedRelease = $Release)
    Assert-WdPythonOrdinaryPath $Release
    if ($PublishedRelease -notmatch '^[A-Za-z]:[\\/]' -or $PublishedRelease.Substring(2).Contains(':')) { throw 'Local Python path required' }
    $destination = Join-Path $Release 'python'
    if ([IO.Directory]::Exists($destination)) {
        Assert-WdPythonDirectory $destination $Plan.Files
        return
    }
    $reserved = New-WdPythonStage $Release $PublishedRelease
    $stage = $reserved.Path
    $failure = $null
    try {
        foreach ($name in $Plan.Sources.Keys) {
            Assert-WdPythonOrdinaryPath $Plan.Sources[$name]
            [IO.File]::Copy($Plan.Sources[$name], (Join-Path $stage $name))
        }
        foreach ($name in $Plan.Generated.Keys) { [IO.File]::WriteAllBytes((Join-Path $stage $name), $Plan.Generated[$name]) }
        Assert-WdPythonDirectory $stage $Plan.Files
        $pathName = $Plan.Generated.Keys | Where-Object { $_ -like '*._pth' }
        $zipName = $Plan.Generated.Keys | Where-Object { $_ -like '*.zip' }
        $pathFile = Join-Path $stage $pathName
        [IO.File]::WriteAllText($pathFile, "$zipName`n.`n", [Text.Encoding]::ASCII)
        Test-WdPythonBootstrap $stage
        [IO.File]::WriteAllBytes($pathFile, $Plan.Generated[$pathName])
        Assert-WdPythonDirectory $stage $Plan.Files
        [IO.Directory]::Move($stage, $destination)
    } catch {
        $failure = $_
        throw
    } finally {
        try {
            if ([IO.Directory]::Exists($stage)) {
                $residue = Remove-WdPythonStage $stage $Plan.Files.Keys
                if ($residue) {
                    # A cleanup failure must not replace the install failure: report both.
                    $reason = if ($null -ne $failure) { $failure.Exception.Message } else { 'Private Python install did not finish' }
                    throw "$reason; stage cleanup failed, residual stage $stage $residue"
                }
            }
        } finally { $reserved.Lock.Dispose() }
    }
}
