#requires -Version 5.1
<#
.SYNOPSIS
    Installs the committed WaggleDance reboot bundle on persistent C: storage.

.DESCRIPTION
    The Git repository remains the source of truth.  This installer refuses a
    dirty or unpushed reboot bundle, copies the exact committed files into a
    commit-addressed directory, verifies every copied hash, and only then
    replaces the small machine-local entry-point wrappers.

    Existing machine-local launchers are copied to a timestamped backup
    directory before replacement.  Runtime bridge state is never copied,
    deleted, reset, or migrated by this script.
#>
[CmdletBinding()]
param(
    [string] $MachineRoot = 'C:\Python',
    [string] $BundleStore = 'C:\Python\wd-reboot-bundles',
    [switch] $SkipTaskRegistration,
    [switch] $SkipGrokResolve,
    # Optional offline wheel directory; every wheel is still hash-verified.
    [string] $WheelSource = '',
    # Explicit operator-approved cold-manifest input, never an activation sidecar.
    # Omission preserves the default (manual execution disabled) manifest.
    [string] $ManualExecutionApprovalRecordPath = '',
    # Optional operator attestation for a previously observed fresh RCO3 session.
    # Does not launch/register a lane; omission leaves enrollment absent.
    [string] $RcoEnrollmentRecordPath = '',
    # Optional, source-bound runtime descriptors; omission keeps the bundle unchanged.
    [string] $MindRuntimeDescriptorSetPath = '',
    # Operator-supplied private policy stays outside the bundle. Only its hash
    # and the independently supplied approval reference enter the manifest.
    [string] $MindIdentifierPolicyPath = '',
    [string] $MindApprovalReferenceSha256 = '',
    # Verify and stage the commit-addressed bundle only: no machine wrapper,
    # data copy, state pointer, Grok resolve or task registration is touched.
    [switch] $StageOnly,
    [switch] $DryRun,
    # The ONE final operator signature stays out of band. An actual install (neither -StageOnly nor -DryRun)
    # must be given the exact pair that -StageOnly printed; otherwise it refuses before any machine file changes.
    [string] $ExpectedFinalCommit = '',
    [string] $ExpectedFinalManifestHash = '',
    # Explicit preview input. The portable launcher integration is separate.
    [string] $HostConfigPath = '',
    [string] $HostTrustPath = '',
    [string] $ExpectedHostTrustSha256 = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Resolve-FullPath {
    param([Parameter(Mandatory)] [string] $Path)
    return [System.IO.Path]::GetFullPath($Path)
}

function Assert-WdPathWithoutReparse {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $TrustedRoot,
        [ValidateSet('Any', 'Directory', 'Leaf')]
        [string] $ExpectedType = 'Any',
        [switch] $AllowMissing
    )

    $candidate = Resolve-FullPath $Path
    $root = Resolve-FullPath $TrustedRoot
    $rootPrefix = $root.TrimEnd('\') + '\'
    if (
        -not $candidate.Equals($root, [StringComparison]::OrdinalIgnoreCase) -and
        -not $candidate.StartsWith(
            $rootPrefix,
            [StringComparison]::OrdinalIgnoreCase
        )
    ) {
        throw "path escaped its trusted root: $candidate"
    }
    $relative = if ($candidate.Equals(
            $root,
            [StringComparison]::OrdinalIgnoreCase
        )) { '' } else { $candidate.Substring($rootPrefix.Length) }
    if (-not (Test-Path -LiteralPath $root)) {
        if ($AllowMissing) { return $candidate }
        throw "required trusted path component is missing: $root"
    }
    $rootItem = Get-Item -LiteralPath $root -Force -ErrorAction Stop
    if (($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "trusted path component cannot be a reparse point: $root"
    }
    $current = $root
    foreach ($segment in @($relative -split '[\\/]')) {
        if (-not $segment) { continue }
        $current = Join-Path $current $segment
        if (-not (Test-Path -LiteralPath $current)) {
            if ($AllowMissing) { return $candidate }
            throw "required trusted path component is missing: $current"
        }
        $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "trusted path component cannot be a reparse point: $current"
        }
    }
    if (
        $ExpectedType -ceq 'Directory' -and
        -not (Test-Path -LiteralPath $candidate -PathType Container)
    ) {
        throw "trusted path is not a directory: $candidate"
    }
    if (
        $ExpectedType -ceq 'Leaf' -and
        -not (Test-Path -LiteralPath $candidate -PathType Leaf)
    ) {
        throw "trusted path is not a file: $candidate"
    }
    return $candidate
}

function Read-WdMindRuntimeFileSnapshot {
    param([string] $Path, [int] $Limit)
    if ($Path -cnotmatch '^[Cc]:\\' -or $Limit -lt 1 -or $Limit -gt 8388608) {
        throw 'Mind descriptor requires a bounded absolute persistent C: path'
    }
    foreach ($part in $Path.Substring(3).Split('\')) {
        if (-not $part -or $part -in @('.', '..') -or $part -match '[<>:"|?*\x00-\x1f]' -or
            $part.EndsWith('.') -or $part.EndsWith(' ') -or
            $part -match '^(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$') {
            throw 'Mind descriptor path is not canonical'
        }
    }
    $full = Assert-WdPathWithoutReparse -Path $Path -TrustedRoot 'C:\' -ExpectedType Leaf
    $stream = [IO.File]::Open($full, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    try {
        if (-not ('WaggleDance.WdMindDescriptorFileV1' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;
namespace WaggleDance {
    public static class WdMindDescriptorFileV1 {
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        private static extern uint GetFinalPathNameByHandleW(SafeFileHandle handle, StringBuilder path, uint length, uint flags);
        public static string FinalPath(SafeFileHandle handle) {
            var path = new StringBuilder(32768);
            uint length = GetFinalPathNameByHandleW(handle, path, (uint)path.Capacity, 0);
            if (length == 0 || length >= path.Capacity) throw new IOException("Mind descriptor handle unavailable");
            return path.ToString();
        }
    }
}
'@
        }
        $opened = [WaggleDance.WdMindDescriptorFileV1]::FinalPath($stream.SafeFileHandle)
        if (-not $opened.Equals(('\\?\' + $full), [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Mind descriptor opened handle differs from its checked path'
        }
        $buffer = New-Object byte[] ($Limit + 1)
        $count = 0
        while ($count -lt $buffer.Length) {
            $read = $stream.Read($buffer, $count, $buffer.Length - $count)
            if ($read -eq 0) { break }
            $count += $read
        }
        if ($count -eq 0 -or $count -gt $Limit) { throw 'Mind descriptor byte budget exceeded' }
        $bytes = New-Object byte[] $count
        [Array]::Copy($buffer, $bytes, $count)
        $text = (New-Object Text.UTF8Encoding($false, $true)).GetString($bytes)
        if (-not [WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator]::IsValid($text)) {
            throw 'Mind descriptor violates strict UTF-8 JSON contract'
        }
        [void](Assert-WdPathWithoutReparse -Path $full -TrustedRoot 'C:\' -ExpectedType Leaf)
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $hash = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant() }
        finally { $sha.Dispose() }
        return [pscustomobject]@{ Path = $full; Limit = $Limit; Bytes = $bytes; Hash = $hash; Text = $text }
    } finally { $stream.Dispose() }
}

function Assert-WdMindRuntimeKeys {
    param($Value, [string[]] $Keys)
    if ($null -eq $Value -or $Value -isnot [pscustomobject]) { throw 'Mind descriptor object required' }
    $names = @($Value.PSObject.Properties.Name)
    if ($names.Count -ne $Keys.Count) { throw 'Mind descriptor field set differs' }
    foreach ($key in $Keys) {
        if ($key -cnotin $names) { throw 'Mind descriptor field set differs' }
    }
}

function Read-WdMindRuntimeDirectorySnapshot {
    param($Path)
    if ($Path -isnot [string] -or $Path.Length -gt 32767 -or $Path -cnotmatch '^[Cc]:\\') {
        throw 'Mind runtime location requires an absolute persistent C: directory'
    }
    foreach ($part in $Path.Substring(3).Split('\')) {
        if (-not $part -or $part.Length -gt 255 -or $part -in @('.', '..') -or
            $part -match '[<>:"|?*\x00-\x1f/]' -or $part.EndsWith('.') -or $part.EndsWith(' ') -or
            $part -match '^(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$') {
            throw 'Mind runtime location path is not canonical'
        }
    }
    $full = Assert-WdPathWithoutReparse -Path $Path -TrustedRoot 'C:\' -ExpectedType Directory
    if (-not ('WaggleDance.WdMindLocationV1' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
namespace WaggleDance {
    [StructLayout(LayoutKind.Sequential)]
    public struct WdMindLocationInformation {
        public uint Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME CreationTime;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastAccessTime;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWriteTime;
        public uint VolumeSerialNumber, FileSizeHigh, FileSizeLow, NumberOfLinks, FileIndexHigh, FileIndexLow;
    }
    public static class WdMindLocationV1 {
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        private static extern uint GetFinalPathNameByHandleW(SafeFileHandle handle, System.Text.StringBuilder path, uint length, uint flags);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        private static extern SafeFileHandle CreateFileW(string name, uint access, uint share, IntPtr security,
            uint disposition, uint flags, IntPtr template);
        [DllImport("kernel32.dll", SetLastError=true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool GetFileInformationByHandle(SafeFileHandle handle, out WdMindLocationInformation info);
        public static string[] Snapshot(string path) {
            // OPEN_EXISTING; BACKUP_SEMANTICS | OPEN_REPARSE_POINT. Metadata only.
            using (var handle = CreateFileW(path, 0, 7, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero)) {
                WdMindLocationInformation info;
                if (handle.IsInvalid || !GetFileInformationByHandle(handle, out info) ||
                    (info.Attributes & 0x10) == 0 || (info.Attributes & 0x400) != 0)
                    throw new IOException("Mind runtime directory handle refused");
                var final = new System.Text.StringBuilder(32768);
                uint length = GetFinalPathNameByHandleW(handle, final, (uint)final.Capacity, 0);
                if (length == 0 || length >= final.Capacity) throw new IOException("Mind runtime directory path unavailable");
                return new string[] { final.ToString(),
                    info.VolumeSerialNumber.ToString("x8") + info.FileIndexHigh.ToString("x8") + info.FileIndexLow.ToString("x8") };
            }
        }
    }
}
'@
    }
    $opened = [WaggleDance.WdMindLocationV1]::Snapshot($full)
    if (-not $opened[0].Equals(('\\?\' + $full), [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Mind runtime directory handle differs from its checked path'
    }
    [void](Assert-WdPathWithoutReparse -Path $full -TrustedRoot 'C:\' -ExpectedType Directory)
    return [pscustomobject]@{ Path = $full; Identity = $opened[1] }
}

function Assert-WdMindRuntimeMessagePolicy {
    param($Policy, [switch] $WithMindWorkers)
    $keys = @('schema', 'lanes', 'types', 'task_scope', 'removed_source_refs', 'max_message_chars', 'max_chunk_chars')
    if ($null -ne $Policy -and $null -ne $Policy.PSObject.Properties['approved_source_refs']) { $keys += 'approved_source_refs' }
    Assert-WdMindRuntimeKeys $Policy $keys
    if ($Policy.schema -isnot [string] -or $Policy.schema -cne 'wd.mind-content-policy.v3' -or
        $Policy.task_scope -isnot [string] -or $Policy.task_scope -cne 'all_tasks' -or
        ($Policy.max_message_chars -isnot [int] -and $Policy.max_message_chars -isnot [long]) -or
        $Policy.max_message_chars -lt 1 -or $Policy.max_message_chars -gt 4096 -or
        ($Policy.max_chunk_chars -isnot [int] -and $Policy.max_chunk_chars -isnot [long]) -or
        $Policy.max_chunk_chars -lt 16 -or $Policy.max_chunk_chars -gt 300) {
        throw 'Mind message policy schema or budget differs'
    }
    $coreBuildLanes = @('codex-lead-1', 'codex-tools-1', 'fable-5')
    $buildLanes = $coreBuildLanes
    if ($WithMindWorkers) { $buildLanes += @('grok-build-1', 'gemini-build-1') }
    foreach ($name in @('lanes', 'types', 'removed_source_refs', 'approved_source_refs')) {
        $property = $Policy.PSObject.Properties[$name]
        if ($null -eq $property) { continue }
        $values = $property.Value
        if ($values -isnot [array] -or $values.Count -gt 4096) { throw 'Mind message policy set type differs' }
        $seen = New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
        foreach ($value in $values) {
            if ($value -isnot [string] -or -not $seen.Add($value)) { throw 'Mind message policy duplicate or invalid item' }
            if ($name -ceq 'lanes') {
                if ($value -cnotin $buildLanes) { throw 'Mind message policy lane differs' }
            } elseif ($name -ceq 'types') {
                if ($value -cnotin @('message', 'wake_request', 'handoff', 'test', 'claim', 'release', 'done', 'milestone', 'status', 'progress', 'decision')) {
                    throw 'Mind message policy event type differs'
                }
            } elseif ($value -cnotmatch '^[0-9a-f]{64}\z') { throw 'Mind message policy source ref differs' }
        }
        if ($name -ceq 'lanes') {
            $required = if ($WithMindWorkers) { $buildLanes } else { $coreBuildLanes }
            if (-not $seen.SetEquals([string[]]$required)) {
                if ($WithMindWorkers) {
                    throw 'Mind enrolled worker package requires all five builder sources'
                }
                throw 'Mind full runtime policy requires the three core sources'
            }
        }
        if ($name -ceq 'types' -and ($values.Count -lt 1 -or $values.Count -gt 11)) { throw 'Mind message policy type set differs' }
    }
}

function Assert-WdMindRuntimeRecords {
    param($Records, [switch] $Interpreter)
    $maxCount = if ($Interpreter) { 1024 } else { 50000 }
    $maxItem = if ($Interpreter) { 536870912L } else { 8589934592L }
    $maxTotal = if ($Interpreter) { 4294967296L } else { 17179869184L }
    if ($Records -isnot [array] -or $Records.Count -lt 1 -or $Records.Count -gt $maxCount) {
        throw 'Mind descriptor record budget differs'
    }
    $files = New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
    $dirs = New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
    $cases = New-Object 'Collections.Generic.Dictionary[string,string]' ([StringComparer]::OrdinalIgnoreCase)
    $roles = @(); $total = 0L
    foreach ($record in $Records) {
        $keys = @('path', 'size', 'sha256')
        if ($Interpreter) { $keys += 'role' }
        Assert-WdMindRuntimeKeys $record $keys
        if ($record.path -isnot [string] -or $record.sha256 -isnot [string] -or
            $record.sha256 -cnotmatch '^[0-9a-f]{64}\z' -or
            ($record.size -isnot [int] -and $record.size -isnot [long]) -or
            $record.size -lt 0 -or $record.size -gt $maxItem) { throw 'Mind descriptor record type differs' }
        $path = $record.path
        # Interpreter parsing applies runtime._path_parts to "assets/" + path.
        $pathBudget = if ($Interpreter) { 4089 } else { 4096 }
        if ($path.Length -gt $pathBudget -or $path.Contains('\')) { throw 'Mind descriptor relative path differs' }
        $parts = $path.Split('/')
        if (-not $Interpreter -and ($parts.Count -lt 2 -or $parts[0] -cnotin @('site', 'model', 'assets'))) {
            throw 'Mind runtime namespace differs'
        }
        $spaceException = -not $Interpreter -and $path -cin @(
            'site/scipy/io/tests/data/Transparent Busy.ani', 'site/setuptools/launcher manifest.xml',
            'site/setuptools/script (dev).tmpl', 'site/setuptools/_vendor/jaraco/text/Lorem ipsum.txt')
        foreach ($part in $parts) {
            if (-not $part -or $part.Length -gt 255 -or $part -in @('.', '..') -or
                $part.StartsWith(' ') -or $part.EndsWith(' ') -or $part.EndsWith('.') -or
                $part -match '^(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$' -or
                (-not $spaceException -and $part -cnotmatch '^[A-Za-z0-9_.+\-]+\z')) {
                throw 'Mind descriptor relative segment differs'
            }
        }
        if (-not $files.Add($path)) { throw 'Mind descriptor duplicate path' }
        for ($i = 0; $i -lt $parts.Count; $i++) {
            $name = ($parts[0..$i] -join '/')
            if ($cases.ContainsKey($name) -and $cases[$name] -cne $name) { throw 'Mind descriptor case collision' }
            $cases[$name] = $name
            if ($i -lt $parts.Count - 1) { [void]$dirs.Add($name) }
        }
        if ($dirs.Count -gt 100000) { throw 'Mind descriptor directory budget exceeded' }
        $total += $record.size
        if ($total -gt $maxTotal) { throw 'Mind descriptor total budget exceeded' }
        if ($Interpreter) {
            if ($record.role -isnot [string] -or $record.role -cnotin @('interpreter', 'stdlib', 'dll')) {
                throw 'Mind interpreter role differs'
            }
            $roles += $record.role
        }
    }
    foreach ($file in $files) { if ($dirs.Contains($file)) { throw 'Mind descriptor file-directory collision' } }
    if ($Interpreter -and (@($roles | Where-Object { $_ -ceq 'interpreter' }).Count -ne 1 -or
        'stdlib' -cnotin $roles -or 'dll' -cnotin $roles)) { throw 'Mind interpreter role set differs' }
}

function Assert-WdMindRuntimeHistoryPrefix {
    param($Value, [switch] $AllowChain)
    # Query-only input. The Python reader still verifies the actual split and
    # bytes. Never discover a prefix, open a live log or infer approval here.
    Assert-WdMindRuntimeKeys $Value @('schema', 'offset', 'generation', 'file_identity', 'prefix_sha256')
    # Match the startup reader's eager source budget (10 GiB / 16).
    $limit = 640MB
    if (($Value.offset -isnot [int] -and $Value.offset -isnot [long]) -or
        $Value.offset -le 0 -or $Value.offset -gt $limit -or
        $Value.file_identity -isnot [string] -or $Value.file_identity -cnotmatch '\Awindows-v1:[0-9a-f]{8}:[0-9a-f]{16}\z' -or
        $Value.prefix_sha256 -isnot [string] -or $Value.prefix_sha256 -cnotmatch '\A[0-9a-f]{64}\z' -or
        $Value.generation -isnot [string]) {
        throw 'Mind history prefix binding differs'
    }
    if ($AllowChain) {
        # Descriptor set v4 only: an explicitly pinned sealed chain head. The
        # chain itself is verified by the pinned Python modules, never here.
        $chain = [regex]::Match($Value.generation, '\Awd-history-chain-v1-([1-9][0-9]{0,8})-([0-9a-f]{64})\z')
        if ($chain.Success) {
            # The descriptor never starts inside the sealed part of a chain.
            $chainSealed = [int]$chain.Groups[1].Value
            if ($chainSealed -gt $limit -or $Value.offset -lt $chainSealed) { throw 'Mind history seal differs' }
            return 'chain'
        }
    }
    $token = [regex]::Match($Value.generation, '\Awd-history-v1-([1-9][0-9]{0,8})-([1-9][0-9]{0,8})-([0-9a-f]{64})\z')
    if (-not $token.Success) { throw 'Mind history generation differs' }
    $sealedSize = [int]$token.Groups[2].Value
    if ([int]$token.Groups[1].Value -ge $sealedSize -or $sealedSize -gt $limit -or
        ($Value.offset -eq $sealedSize -and $Value.prefix_sha256 -cne $token.Groups[3].Value)) {
        throw 'Mind history seal differs'
    }
    return 'legacy'
}

function Assert-WdMindRuntimeOwnerGrant {
    param($Value, $Snapshot, [string] $HistoryHash)
    # Optional history owner grant (descriptor set v4). Exactly the v1 form the
    # manual owner launcher accepts: one bare object, four keys, bound to the
    # history descriptor staged beside it. The policy digest is compared with
    # the operator policy approval by Assert-WdMindRuntimeOwnerGrantPolicy.
    $bytes = $Snapshot.Bytes
    $end = $bytes.Length
    while ($end -gt 0 -and ($bytes[$end - 1] -eq 10 -or $bytes[$end - 1] -eq 13)) { $end-- }
    if ($end -lt 2 -or $bytes[0] -ne 0x7b -or $bytes[$end - 1] -ne 0x7d) { throw 'Mind owner history grant object required' }
    Assert-WdMindRuntimeKeys $Value @('schema', 'identifier_policy_sha256', 'descriptor_sha256', 'refresh')
    if ($Value.refresh -isnot [string] -or $Value.refresh -cne 'same_generation_append_only' -or
        $Value.identifier_policy_sha256 -isnot [string] -or $Value.identifier_policy_sha256 -cnotmatch '\A[0-9a-f]{64}\z' -or
        $Value.descriptor_sha256 -isnot [string] -or $HistoryHash -cnotmatch '\A[0-9a-f]{64}\z' -or
        $Value.descriptor_sha256 -cne $HistoryHash) {
        throw 'Mind owner history grant binding differs'
    }
}

function Assert-WdMindRuntimeOwnerGrantPolicy {
    param($Set, $Approval)
    if ($null -eq $Set) { return }
    $policy = $Set.PSObject.Properties['OwnerGrantPolicy']
    if ($null -eq $policy) { return }
    if ($null -eq $Approval -or $Approval.PolicyHash -isnot [string] -or
        $policy.Value -isnot [string] -or $Approval.PolicyHash -cne $policy.Value) {
        throw 'Mind owner history grant requires the matching operator policy approval'
    }
}

function Assert-WdMindRuntimeHistoryModules {
    param($Set, $SourceHashes)
    if ($null -eq $Set) { return }
    $kind = $Set.PSObject.Properties['HistoryKind']
    if ($null -eq $kind -or $kind.Value -cne 'chain') { return }
    # A chain generation is only stageable with the exact reviewed chain code.
    foreach ($pair in @(
        @('tools-bootstrap/tools/bridge_segment_chain.py', '5b2acce3499685133b77e3c325ad307ccf1f6bd14f11ffca2014ab177e8e3928'),
        @('tools-bootstrap/tools/bridge_chain_source.py', 'fdc993bbb2422edcce2a23d11e6642e44a1a8bc4b3c6140caae9c647c011f8ae'))) {
        if (-not $SourceHashes.Contains($pair[0]) -or $SourceHashes[$pair[0]] -isnot [string] -or
            $SourceHashes[$pair[0]] -ine $pair[1]) {
            throw 'Mind history chain module differs from exact source package'
        }
    }
}

function Read-WdMindRuntimeDescriptorSet {
    param([string] $Path, [string] $SourceCommit, [string] $WorkerSha256, [switch] $WithMindWorkers)
    if ($Path -ceq '') { return $null }
    if ($SourceCommit -cnotmatch '^[0-9a-f]{40}\z' -or $WorkerSha256 -cnotmatch '^[0-9a-f]{64}\z') {
        throw 'Mind descriptors require exact archived source pins'
    }
    $outer = Read-WdMindRuntimeFileSnapshot -Path $Path -Limit 16384
    $document = ConvertFrom-Json -InputObject $outer.Text -ErrorAction Stop
    Assert-WdMindRuntimeKeys $document @('schema', 'source_commit', 'files')
    if ($document.schema -isnot [string] -or $document.source_commit -isnot [string] -or
        $document.schema -cnotin @('wd.mind-runtime-descriptor-set.v1', 'wd.mind-runtime-descriptor-set.v2',
                                   'wd.mind-runtime-descriptor-set.v3', 'wd.mind-runtime-descriptor-set.v4') -or
        $document.source_commit -cne $SourceCommit) {
        throw 'Mind descriptor set source binding differs'
    }
    $schemas = [ordered]@{
        'wd-mind-runtime-manifest.json' = 'wd.q4-runtime-manifest.v1'
        'wd-mind-interpreter-identity.json' = 'wd.q4-interpreter-identity.v1'
        'wd-mind-e5-encoder-binding.json' = 'wd.mind-memory-encoder-binding.v1'
    }
    $limits = @(8388608, 1048576, 65536)
    $withOwnerGrant = $document.schema -ceq 'wd.mind-runtime-descriptor-set.v4'
    $withHistory = $withOwnerGrant -or $document.schema -ceq 'wd.mind-runtime-descriptor-set.v3'
    $withLocation = $withHistory -or $document.schema -ceq 'wd.mind-runtime-descriptor-set.v2'
    if ($withLocation) {
        $schemas['wd-mind-runtime-location.json'] = 'wd.mind-runtime-location.v1'
        $schemas['wd-mind-message-policy.json'] = 'wd.mind-content-policy.v3'
        $limits += @(16384, 65536)
    }
    if ($withHistory) {
        if ($outer.Text -cnotmatch '\A[ \t\r\n]*\{') { throw 'Mind descriptor set object required' }
        $schemas['wd-mind-history-prefix.json'] = 'wd.mind-history-prefix.v1'
        $limits += 4096
    }
    if ($withOwnerGrant) {
        $schemas['wd-mind-owner-history.json'] = 'wd.mind-owner-history.v1'
        $limits += 4096
    }
    Assert-WdMindRuntimeKeys $document.files @($schemas.Keys)
    $snapshots = [ordered]@{}; $parsed = @{}; $index = 0
    foreach ($name in $schemas.Keys) {
        $pin = $document.files.PSObject.Properties[$name].Value
        Assert-WdMindRuntimeKeys $pin @('sha256', 'schema')
        if ($pin.sha256 -isnot [string] -or $pin.sha256 -cnotmatch '^[0-9a-f]{64}\z' -or
            $pin.schema -isnot [string] -or $pin.schema -cne $schemas[$name]) {
            throw 'Mind descriptor pin or schema differs'
        }
        $snapshot = Read-WdMindRuntimeFileSnapshot -Path (Join-Path (Split-Path -Parent $outer.Path) $name) -Limit $limits[$index]
        $index++
        if ($snapshot.Hash -cne $pin.sha256) { throw 'Mind descriptor hash mismatch' }
        # ConvertFrom-Json can unwrap a singleton top-level array.
        if ($withHistory -and $snapshot.Text -cnotmatch '\A[ \t\r\n]*\{') { throw 'Mind descriptor object required' }
        $value = ConvertFrom-Json -InputObject $snapshot.Text -ErrorAction Stop
        if ($value.schema -isnot [string] -or $value.schema -cne $schemas[$name]) { throw 'Mind descriptor payload schema differs' }
        $snapshots[$name] = $snapshot; $parsed[$name] = $value
    }
    $historyKind = ''
    if ($withHistory) {
        $historyKind = [string](Assert-WdMindRuntimeHistoryPrefix $parsed['wd-mind-history-prefix.json'] -AllowChain:$withOwnerGrant)
        if ($historyKind -cnotin @('legacy', 'chain')) { throw 'Mind history generation differs' }
    }
    if ($withOwnerGrant) {
        Assert-WdMindRuntimeOwnerGrant -Value $parsed['wd-mind-owner-history.json'] `
            -Snapshot $snapshots['wd-mind-owner-history.json'] -HistoryHash $snapshots['wd-mind-history-prefix.json'].Hash
    }
    $runtime = $parsed['wd-mind-runtime-manifest.json']
    Assert-WdMindRuntimeKeys $runtime @('schema', 'generation', 'revision', 'files')
    if ($runtime.generation -isnot [string] -or $runtime.revision -isnot [string] -or
        $runtime.generation -cnotmatch '^(?:[0-9a-f]{40}|[0-9a-f]{64})\z' -or
        $runtime.revision -cnotmatch '^(?:[0-9a-f]{40}|[0-9a-f]{64})\z') { throw 'Mind runtime revision differs' }
    Assert-WdMindRuntimeRecords $runtime.files
    $identity = $parsed['wd-mind-interpreter-identity.json']
    Assert-WdMindRuntimeKeys $identity @('schema', 'files')
    Assert-WdMindRuntimeRecords $identity.files -Interpreter
    $binding = $parsed['wd-mind-e5-encoder-binding.json']
    Assert-WdMindRuntimeKeys $binding @('schema', 'encoder', 'code_sha256', 'passage_policy', 'query_policy')
    Assert-WdMindRuntimeKeys $binding.encoder @('model', 'revision', 'weights_sha256')
    $weights = @($runtime.files | Where-Object { $_.path -ceq 'model/model.safetensors' })
    if ($weights.Count -ne 1 -or $binding.code_sha256 -isnot [string] -or
        $binding.encoder.model -isnot [string] -or $binding.encoder.revision -isnot [string] -or
        $binding.encoder.weights_sha256 -isnot [string] -or $binding.code_sha256 -cne $WorkerSha256 -or
        $binding.encoder.model -cne 'intfloat/multilingual-e5-small' -or
        $binding.encoder.revision -cne $runtime.revision -or $binding.encoder.weights_sha256 -cne $weights[0].sha256) {
        throw 'Mind encoder source/runtime binding differs'
    }
    foreach ($name in @('passage', 'query')) {
        $policy = $binding.PSObject.Properties[$name + '_policy'].Value
        Assert-WdMindRuntimeKeys $policy @('prefix', 'truncate_chars', 'normalize', 'dtype', 'dim')
        if ($policy.prefix -isnot [string] -or $policy.dtype -isnot [string] -or
            $policy.prefix -cne ($name + ': ') -or $policy.dtype -cne 'float32' -or
            $policy.normalize -isnot [bool] -or -not $policy.normalize -or
            ($policy.truncate_chars -isnot [int] -and $policy.truncate_chars -isnot [long]) -or
            $policy.truncate_chars -ne 2000 -or
            ($policy.dim -isnot [int] -and $policy.dim -isnot [long]) -or
            $policy.dim -ne 384) { throw 'Mind encoder policy differs' }
    }
    $result = [pscustomobject]@{ Outer = $outer; Files = $snapshots }
    if ($withHistory) { $result | Add-Member -NotePropertyName HistoryKind -NotePropertyValue $historyKind }
    if ($withOwnerGrant) {
        $result | Add-Member -NotePropertyName OwnerGrantPolicy `
            -NotePropertyValue ([string]$parsed['wd-mind-owner-history.json'].identifier_policy_sha256)
    }
    if ($withLocation) {
        $location = $parsed['wd-mind-runtime-location.json']
        Assert-WdMindRuntimeKeys $location @('schema', 'source_commit', 'runtime_root', 'interpreter_root',
            'runtime_manifest_sha256', 'interpreter_identity_sha256', 'encoder_binding_sha256')
        if ($location.source_commit -isnot [string] -or $location.source_commit -cne $SourceCommit) {
            throw 'Mind runtime location source commit differs'
        }
        foreach ($pair in @(@('runtime_manifest_sha256', 'wd-mind-runtime-manifest.json'),
                             @('interpreter_identity_sha256', 'wd-mind-interpreter-identity.json'),
                             @('encoder_binding_sha256', 'wd-mind-e5-encoder-binding.json'))) {
            $pin = $location.PSObject.Properties[$pair[0]].Value
            if ($pin -isnot [string] -or $pin -cne $snapshots[$pair[1]].Hash) { throw 'Mind runtime location descriptor pin differs' }
        }
        $runtimeRoot = Read-WdMindRuntimeDirectorySnapshot $location.runtime_root
        $interpreterRoot = Read-WdMindRuntimeDirectorySnapshot $location.interpreter_root
        $rootPrefix = $runtimeRoot.Path.TrimEnd('\') + '\'
        $interpreterPrefix = $interpreterRoot.Path.TrimEnd('\') + '\'
        if ($rootPrefix.StartsWith($interpreterPrefix, [StringComparison]::OrdinalIgnoreCase) -or
            $interpreterPrefix.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Mind runtime and interpreter roots must be disjoint'
        }
        Assert-WdMindRuntimeMessagePolicy $parsed['wd-mind-message-policy.json'] -WithMindWorkers:$WithMindWorkers
        Write-Host ('Mind message sources: ' + ($parsed['wd-mind-message-policy.json'].lanes -join ', '))
        $result | Add-Member -NotePropertyName LocationRoots -NotePropertyValue @($runtimeRoot, $interpreterRoot)
    }
    return $result
}

function Assert-WdMindRuntimeDescriptorInputs {
    param($Set)
    if ($null -eq $Set) { return }
    foreach ($snapshot in @($Set.Outer) + @($Set.Files.Values)) {
        $current = Read-WdMindRuntimeFileSnapshot -Path $snapshot.Path -Limit $snapshot.Limit
        if ($current.Hash -cne $snapshot.Hash) { throw 'Mind descriptor input changed after validation' }
    }
    $locations = $Set.PSObject.Properties['LocationRoots']
    if ($null -ne $locations) {
        foreach ($snapshot in $locations.Value) {
            $current = Read-WdMindRuntimeDirectorySnapshot $snapshot.Path
            if ($current.Identity -cne $snapshot.Identity) { throw 'Mind runtime directory changed after validation' }
        }
    }
}

function Add-WdMindRuntimeDescriptorFiles {
    param($Set, $SourceHashes, $SourcePaths, [string] $StagingRoot)
    if ($null -eq $Set) { return }
    Assert-WdMindRuntimeDescriptorInputs $Set
    foreach ($name in $Set.Files.Keys) {
        if ($SourceHashes.Contains($name) -or $SourcePaths.Contains($name)) { throw 'Mind descriptor name already exists in source commit' }
    }
    [void](Assert-WdPathWithoutReparse -Path $StagingRoot -TrustedRoot 'C:\' -AllowMissing)
    if (Test-Path -LiteralPath $StagingRoot) { throw 'Mind descriptor staging directory already exists' }
    [void](New-Item -ItemType Directory -Path $StagingRoot)
    [void](Assert-WdPathWithoutReparse -Path $StagingRoot -TrustedRoot 'C:\' -ExpectedType Directory)
    foreach ($name in $Set.Files.Keys) {
        $snapshot = $Set.Files[$name]
        $destination = Join-Path $StagingRoot $name
        $output = [IO.File]::Open($destination, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $output.Write($snapshot.Bytes, 0, $snapshot.Bytes.Length) } finally { $output.Dispose() }
        $staged = Read-WdMindRuntimeFileSnapshot -Path $destination -Limit $snapshot.Limit
        if ($staged.Hash -cne $snapshot.Hash) { throw 'Mind descriptor staging hash differs' }
        $SourceHashes[$name] = $snapshot.Hash.ToUpperInvariant()
        $SourcePaths[$name] = $destination
    }
    # These are caller-selected descriptor pins, not authentication of assets,
    # model/interpreter execution, operator approval, or a same-user ABA defense.
    Assert-WdMindRuntimeDescriptorInputs $Set
}

function New-WdMindPolicyApprovalDescriptor {
    param([string] $PolicyPath, [string] $ApprovalReferenceSha256)
    if ($PolicyPath -ceq '' -and $ApprovalReferenceSha256 -ceq '') { return $null }
    if ($PolicyPath -ceq '' -or $ApprovalReferenceSha256 -cnotmatch '\A[0-9a-fA-F]{64}\z') {
        throw 'Mind policy path and approval reference must both be supplied'
    }
    $snapshot = Read-WdMindRuntimeFileSnapshot -Path $PolicyPath -Limit 65536
    if ($snapshot.Bytes.Length -ge 3 -and $snapshot.Bytes[0] -eq 0xef -and
        $snapshot.Bytes[1] -eq 0xbb -and $snapshot.Bytes[2] -eq 0xbf) { throw 'Mind policy encoding differs' }
    # Schema and identifier semantics are checked by the pinned reader. This
    # staging step binds bytes; it does not assert that the policy is usable.
    $reference = $ApprovalReferenceSha256.ToLowerInvariant()
    $text = '{"approval_reference_sha256":"' + $reference + '","identifier_policy_sha256":"' +
        $snapshot.Hash + '","schema":"wd.mind-identifier-policy-approval.v1"}'
    $bytes = (New-Object Text.UTF8Encoding($false, $true)).GetBytes($text)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $hash = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
    # Do not retain the policy text or bytes in the returned object.
    return [pscustomobject]@{ PolicyPath=$snapshot.Path; PolicyHash=$snapshot.Hash;
        DescriptorBytes=$bytes; DescriptorHash=$hash }
}

function Assert-WdMindPolicyApprovalInput {
    param($Approval)
    if ($null -eq $Approval) { return }
    $snapshot = Read-WdMindRuntimeFileSnapshot -Path $Approval.PolicyPath -Limit 65536
    if ($snapshot.Hash -cne $Approval.PolicyHash) { throw 'Mind policy input changed after validation' }
}

function Add-WdMindPolicyApprovalDescriptor {
    param($Approval, $SourceHashes, $SourcePaths, [string] $StagingRoot)
    if ($null -eq $Approval) { return }
    Assert-WdMindPolicyApprovalInput $Approval
    $name = 'wd-mind-identifier-policy-approval.json'
    if ($SourceHashes.Contains($name) -or $SourcePaths.Contains($name)) { throw 'Mind approval descriptor already exists' }
    [void](Assert-WdPathWithoutReparse -Path $StagingRoot -TrustedRoot 'C:\' -ExpectedType Directory)
    $path = Join-Path $StagingRoot $name
    $stream = [IO.File]::Open($path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try { $stream.Write($Approval.DescriptorBytes, 0, $Approval.DescriptorBytes.Length) } finally { $stream.Dispose() }
    $staged = Read-WdMindRuntimeFileSnapshot -Path $path -Limit 65536
    if ($staged.Hash -cne $Approval.DescriptorHash) { throw 'Mind approval descriptor staging hash differs' }
    $SourceHashes[$name] = $Approval.DescriptorHash.ToUpperInvariant()
    $SourcePaths[$name] = $path
    Assert-WdMindPolicyApprovalInput $Approval
}

function Assert-ChildPath {
    param(
        [Parameter(Mandatory)] [string] $Parent,
        [Parameter(Mandatory)] [string] $Child
    )
    $parentFull = (Resolve-FullPath $Parent).TrimEnd('\') + '\'
    $childFull = Resolve-FullPath $Child
    if (-not $childFull.StartsWith(
            $parentFull,
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
        throw "unsafe deployment path outside '$parentFull': $childFull"
    }
    return $childFull
}

function Write-Utf8NoBomAtomic {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $Content
    )
    $parent = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $parent -PathType Container)) {
        [void](New-Item -ItemType Directory -Path $parent -Force)
    }
    $temporary = Join-Path $parent (
        '.{0}.{1}.tmp' -f ([System.IO.Path]::GetFileName($Path)), ([guid]::NewGuid().ToString('N'))
    )
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    try {
        [System.IO.File]::WriteAllText($temporary, $Content, $utf8)
        Move-Item -LiteralPath $temporary -Destination $Path -Force
    }
    finally {
        if (Test-Path -LiteralPath $temporary -PathType Leaf) {
            Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue
        }
    }
}

function Read-Utf8DeploymentSnapshot {
    param([Parameter(Mandatory)] [string] $Path)

    $bytes = [IO.File]::ReadAllBytes($Path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $hash = [BitConverter]::ToString(
            $sha.ComputeHash($bytes)
        ).Replace('-', '')
    }
    finally {
        $sha.Dispose()
    }
    $text = [Text.Encoding]::UTF8.GetString($bytes)
    if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) {
        $text = $text.Substring(1)
    }
    return [pscustomobject]@{ Hash = $hash; Text = $text }
}

function Read-WdManualExecutionApprovalText {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [string] $ExpectedSha256 = ''
    )
    if ($Path -cnotmatch '^[Cc]:[\\/]') {
        throw 'manual execution approval record must use an absolute persistent C: path'
    }
    $full = Assert-WdPathWithoutReparse -Path $Path -TrustedRoot 'C:\' -ExpectedType Leaf
    $stream = [IO.File]::Open($full, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    try {
        # Bind the read to the opened file, not a separately checked path that
        # an ancestor rename/junction can redirect before File.Open.
        if (-not ('WaggleDance.WdManualApprovalFileV1' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;
namespace WaggleDance {
    public static class WdManualApprovalFileV1 {
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        private static extern uint GetFinalPathNameByHandleW(
            SafeFileHandle handle, StringBuilder path, uint length, uint flags);
        public static string FinalPath(SafeFileHandle handle) {
            var path = new StringBuilder(32768);
            uint length = GetFinalPathNameByHandleW(handle, path, (uint)path.Capacity, 0);
            if (length == 0 || length >= path.Capacity)
                throw new IOException("manual execution approval handle path is unavailable");
            return path.ToString();
        }
    }
}
'@
        }
        $openedPath = [WaggleDance.WdManualApprovalFileV1]::FinalPath($stream.SafeFileHandle)
        if (-not $openedPath.StartsWith('\\?\', [StringComparison]::Ordinal) -or
            -not $openedPath.Substring(4).Equals($full, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'manual execution approval opened handle differs from its checked path'
        }
        # Bound the actual read, not just a racy pre-read file length.
        $bytes = New-Object byte[] 16385
        $count = 0
        while ($count -lt $bytes.Length) {
            $read = $stream.Read($bytes, $count, $bytes.Length - $count)
            if ($read -eq 0) { break }
            $count += $read
        }
        if ($count -eq 0 -or $count -gt 16384) {
            throw 'manual execution approval record must contain 1 to 16384 UTF-8 bytes'
        }
        $utf8 = New-Object Text.UTF8Encoding($false, $true)
        if ($ExpectedSha256 -cne '') {
            $digest = [Security.Cryptography.SHA256]::Create()
            try {
                $actual = [BitConverter]::ToString($digest.ComputeHash($bytes, 0, $count)).Replace('-', '')
            }
            finally {
                $digest.Dispose()
            }
            if ($actual -cne $ExpectedSha256.ToUpperInvariant()) {
                throw 'Host stage trust record SHA-256 differs from the independent pin.'
            }
        }
        $text = $utf8.GetString($bytes, 0, $count)
        if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) { $text = $text.Substring(1) }
        return $text
    } finally {
        $stream.Dispose()
    }
}

function ConvertFrom-WdManualExecutionApprovalRecord {
    param(
        [Parameter(Mandatory)] [AllowEmptyString()] [string] $Text,
        [Parameter(Mandatory)] [string] $SourceCommit,
        [Parameter(Mandatory)] [string] $DefinitionHash,
        [Parameter(Mandatory)] $Definition,
        [Parameter(Mandatory)] [string[]] $FleetAgentNames
    )
    # Reuse the exact archived reader's strict duplicate/ASCII JSON contract;
    # ConvertFrom-Json alone loses duplicate keys and permits type coercion.
    if (-not ('WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator' -as [type]) -or
        $Text.Length -gt 16384 -or -not $Text.TrimStart().StartsWith('{') -or
        -not [WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator]::IsValid($Text)) {
        throw 'manual execution approval record violates the strict JSON contract'
    }
    $record = ConvertFrom-Json -InputObject $Text -ErrorAction Stop
    $names = @($record.PSObject.Properties.Name | Sort-Object)
    if ($record -isnot [pscustomobject] -or
        ($names -join ',') -cne 'agent,approval_reference_sha256,definition_sha256,enabled,schema,source_commit,tools') {
        throw 'manual execution approval record must have exactly the seven canonical fields'
    }
    foreach ($name in @('schema', 'agent', 'source_commit', 'definition_sha256', 'approval_reference_sha256')) {
        if ($record.$name -isnot [string]) { throw 'manual execution approval string field has the wrong type' }
    }
    $agents = @('codex-lead-1', 'codex-tools-1', 'fable-5', 'claude-rco-1', 'claude-rco-2', 'claude-rco-3')
    $manualPaths = @('tools/merge_with_bridge_receipt.py', 'tools/write_bridge_consensus_merge_receipt.py')
    if ($record.schema -cne 'wd.bridge-manual-execution-activation.v1' -or
        $record.enabled -isnot [bool] -or $record.enabled -ne $true -or
        $SourceCommit -cnotmatch '^[0-9a-f]{40}$' -or $record.source_commit -cne $SourceCommit -or
        $DefinitionHash -cnotmatch '^[0-9A-F]{64}$' -or $record.definition_sha256 -cne $DefinitionHash -or
        $record.approval_reference_sha256 -cnotmatch '\A[0-9A-Fa-f]{64}\z' -or
        $record.agent -cnotin $agents -or $record.agent -cnotin $FleetAgentNames -or
        $record.tools -isnot [Array] -or $record.tools.Count -ne 2) {
        throw 'manual execution approval binding or field type is invalid'
    }
    foreach ($tool in $record.tools) {
        if ($tool -isnot [string]) { throw 'manual execution approval tool has the wrong type' }
    }
    if ((@($record.tools | Sort-Object) -join ',') -cne ($manualPaths -join ',')) {
        throw 'manual execution approval must name exactly the two fixed tools'
    }
    foreach ($tool in $manualPaths) {
        if ($tool -cnotin @($Definition.python_files)) {
            throw 'manual execution approval driver is absent from the selected pinned package'
        }
    }
    $capability = $Definition.PSObject.Properties['manual_execution_capability']
    if ($null -eq $capability -or
        [string]$capability.Value.schema -cne 'wd.bridge-manual-execution.v1' -or
        [string]$capability.Value.invocation_marker -cne '--wd-manual-execution' -or
        [string]$capability.Value.entrypoints.merge -cne $manualPaths[0] -or
        [string]$capability.Value.entrypoints.receipt -cne $manualPaths[1]) {
        throw 'manual execution approval does not match the selected package capability'
    }
    # Derive these bindings from the selected package; a hash is not a signature.
    return [ordered]@{
        schema = 'wd.bridge-manual-execution-activation.v1'
        enabled = $true
        agent = $record.agent
        source_commit = $SourceCommit
        definition_sha256 = $DefinitionHash
        approval_reference_sha256 = $record.approval_reference_sha256
        tools = $manualPaths
    }
}

function Assert-WdManualExecutionManifestBinding {
    param(
        [Parameter(Mandatory)] $Deployment,
        [AllowNull()] $ExpectedActivation,
        [Parameter(Mandatory)] [string] $SourceCommit,
        [Parameter(Mandatory)] [string] $DefinitionHash,
        [Parameter(Mandatory)] $Definition,
        [Parameter(Mandatory)] [AllowEmptyCollection()] [string[]] $FleetAgentNames
    )
    $property = $Deployment.PSObject.Properties['manual_execution']
    if ($null -eq $ExpectedActivation) {
        if ($null -ne $property) { throw 'existing manifest has an unrequested manual execution activation' }
        return
    }
    if ($null -eq $property) { throw 'existing manifest is missing the requested manual execution activation' }
    $actual = ConvertFrom-WdManualExecutionApprovalRecord -Text ($property.Value | ConvertTo-Json -Depth 8 -Compress) `
        -SourceCommit $SourceCommit -DefinitionHash $DefinitionHash -Definition $Definition -FleetAgentNames $FleetAgentNames
    if (($actual | ConvertTo-Json -Depth 8 -Compress) -cne ($ExpectedActivation | ConvertTo-Json -Depth 8 -Compress)) {
        throw 'existing manifest manual execution activation differs from the explicit approval record'
    }
}

function ConvertFrom-WdRcoEnrollmentRecord {
    param(
        [Parameter(Mandatory)] [AllowEmptyString()] [string] $Text,
        [Parameter(Mandatory)] [string] $SourceCommit
    )
    if (-not ('WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator' -as [type]) -or
        $Text.Length -gt 16384 -or -not $Text.TrimStart().StartsWith('{') -or
        -not [WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator]::IsValid($Text)) {
        throw 'RCO enrollment violates the strict bounded JSON contract'
    }
    $jsonArguments = @{ InputObject = $Text; ErrorAction = 'Stop' }
    if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) {
        $jsonArguments['DateKind'] = 'String'
    }
    $record = ConvertFrom-Json @jsonArguments
    $keys = @('schema','agent','agent_uuid','generation','session_id','run_id',
        'native_conversation_id','cli_kind','native_pid','launcher_pid',
        'native_process_start_utc','observed_at_utc','token_integrity','elevated',
        'fresh_history_free','no_mind_authorship','no_measurement_case_access')
    if ($record -isnot [pscustomobject] -or
        (@($record.PSObject.Properties.Name | Sort-Object) -join ',') -cne (@($keys | Sort-Object) -join ',')) {
        throw 'RCO enrollment requires exactly the seventeen v1 fields'
    }
    foreach ($key in @('schema','agent','agent_uuid','generation','session_id','run_id',
        'native_conversation_id','cli_kind','native_process_start_utc','observed_at_utc','token_integrity')) {
        if ($record.$key -isnot [string] -or [string]::IsNullOrWhiteSpace($record.$key) -or
            $record.$key -cne $record.$key.Trim()) {
            throw 'RCO enrollment string field has invalid type or whitespace'
        }
    }
    $roleUuid = '3c7f49d1-5ac4-4ca3-8ff5-6c97c07bcd50'
    if ($record.schema -cne 'wd.rco-enrollment.v1' -or $record.agent -cne 'claude-rco-3' -or
        $record.agent_uuid -cne $roleUuid -or $SourceCommit -cnotmatch '\A[0-9a-f]{40}\z' -or
        $record.generation.ToLowerInvariant() -cne $SourceCommit -or
        $record.native_conversation_id -cnotmatch '\A[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\z' -or
        $record.native_conversation_id.ToLowerInvariant() -ceq $roleUuid -or
        $record.cli_kind -cne 'claude.exe' -or $record.token_integrity -cne 'Medium') {
        throw 'RCO enrollment identity, generation or medium-token attestation is invalid'
    }
    foreach ($key in @('native_pid','launcher_pid')) {
        if (($record.$key -isnot [int] -and $record.$key -isnot [long]) -or $record.$key -le 0) {
            throw 'RCO enrollment process IDs must be positive native JSON integers'
        }
    }
    foreach ($key in @('fresh_history_free','no_mind_authorship','no_measurement_case_access')) {
        if ($record.$key -isnot [bool] -or $record.$key -ne $true) {
            throw 'RCO enrollment requires explicit operator attestations'
        }
    }
    if ($record.elevated -isnot [bool] -or $record.elevated -ne $false) {
        throw 'RCO enrollment refuses elevated or unknown token state'
    }
    $times = @()
    foreach ($key in @('native_process_start_utc','observed_at_utc')) {
        $match = [regex]::Match($record.$key, '\A([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?(?:Z|\+00:00)\z')
        if (-not $match.Success) { throw 'RCO enrollment requires an explicit UTC observation' }
        $second = [datetime]::ParseExact($match.Groups[1].Value, "yyyy-MM-dd'T'HH:mm:ss", [Globalization.CultureInfo]::InvariantCulture)
        # Preserve fractional precision beyond DateTime ticks, like the Python reader.
        $times += $second.ToString('yyyyMMddHHmmss', [Globalization.CultureInfo]::InvariantCulture) + $match.Groups[2].Value.PadRight(9, '0')
    }
    if ([string]::CompareOrdinal($times[0], $times[1]) -gt 0) {
        throw 'RCO enrollment observation precedes process start'
    }
    # This is an operator-attested prior observation, NOT a future PID pin or
    # a cryptographic certificate. Runtime adoption remains a separate decision.
    $result = [ordered]@{}
    foreach ($key in $keys) { $result[$key] = $record.$key }
    return $result
}

function Add-WdRcoEnrollmentToManifest {
    param([Parameter(Mandatory)] $Manifest, [AllowNull()] $Enrollment)
    if ($null -ne $Enrollment) {
        $Manifest['rco_enrollments'] = [ordered]@{ 'claude-rco-3' = $Enrollment }
    }
}

function Assert-WdRcoEnrollmentManifestBinding {
    param([Parameter(Mandatory)] $Deployment, [AllowNull()] $ExpectedEnrollment,
        [Parameter(Mandatory)] [string] $SourceCommit)
    $property = $Deployment.PSObject.Properties['rco_enrollments']
    if ($null -eq $ExpectedEnrollment) {
        if ($null -ne $property) { throw 'existing manifest contains unrequested RCO enrollment' }
        return
    }
    if ($null -eq $property -or $property.Value -isnot [pscustomobject] -or
        (@($property.Value.PSObject.Properties.Name) -join ',') -cne 'claude-rco-3') {
        throw 'existing manifest is missing or changes the requested RCO enrollment'
    }
    $actual = ConvertFrom-WdRcoEnrollmentRecord -Text ($property.Value.'claude-rco-3' | ConvertTo-Json -Depth 8 -Compress) -SourceCommit $SourceCommit
    if (($actual | ConvertTo-Json -Depth 8 -Compress) -cne ($ExpectedEnrollment | ConvertTo-Json -Depth 8 -Compress)) {
        throw 'existing manifest RCO enrollment differs from the explicit attestation'
    }
}

function Read-WdHostStageTrust {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $ExpectedSha256
    )

    if ($ExpectedSha256 -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw 'Host stage trust requires an independent SHA-256.'
    }
    $text = Read-WdManualExecutionApprovalText -Path $Path -ExpectedSha256 $ExpectedSha256
    $trust = ConvertFrom-Json -InputObject $text -ErrorAction Stop
    $fields = @(
        'schema', 'source_commit', 'primary_repo_root', 'git_executable',
        'git_sha256', 'python_executable', 'python_sha256'
    )
    $names = @($trust.PSObject.Properties | ForEach-Object { $_.Name })
    if ($names.Count -ne $fields.Count -or @($names | Where-Object { $_ -cnotin $fields }).Count) {
        throw 'Host stage trust contains missing or unsupported fields.'
    }
    foreach ($name in $fields) {
        $value = $trust.PSObject.Properties[$name].Value
        if ($value -isnot [string] -or [string]::IsNullOrWhiteSpace($value)) {
            throw "Invalid host stage trust field '$name'."
        }
    }
    if ($trust.schema -cne 'wd.host-stage-trust.v1' -or
        $trust.source_commit -cnotmatch '^[0-9a-f]{40}$' -or
        $trust.git_sha256 -cnotmatch '^[0-9A-Fa-f]{64}$' -or
        $trust.python_sha256 -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw 'Host stage trust schema, commit or executable SHA-256 is invalid.'
    }

    $sourceRoot = Assert-WdPathWithoutReparse -Path $trust.primary_repo_root -TrustedRoot 'C:\' -ExpectedType Directory
    if ($sourceRoot -ieq 'C:\' -or -not $sourceRoot.Equals($trust.primary_repo_root, [StringComparison]::OrdinalIgnoreCase) -or
        $sourceRoot -match '(?i)\\[^\\]+\.zip(?:\\|$)' -or
        ([IO.DriveInfo]::new('C:\')).DriveType -ne [IO.DriveType]::Fixed) {
        throw 'Host stage trust requires a canonical persistent C: repository root.'
    }
    foreach ($tempPath in @([IO.Path]::GetTempPath(), $env:TEMP, $env:TMP)) {
        if ([string]::IsNullOrWhiteSpace($tempPath)) { continue }
        $tempRoot = [IO.Path]::GetFullPath($tempPath).TrimEnd('\')
        if ($sourceRoot.Equals($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
            $sourceRoot.StartsWith($tempRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Host stage trust cannot use a repository in a temporary directory.'
        }
    }

    [pscustomobject]@{
        Sha256 = $ExpectedSha256.ToLowerInvariant()
        SourceCommit = $trust.source_commit
        SourceRoot = $sourceRoot
        GitPath = $trust.git_executable
        GitSha256 = $trust.git_sha256.ToUpperInvariant()
        PythonPath = $trust.python_executable
        PythonSha256 = $trust.python_sha256.ToUpperInvariant()
    }
}

function Open-WdHostStageExecutable {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $ExpectedSha256
    )

    if ($ExpectedSha256 -cnotmatch '^[0-9A-F]{64}$' -or $Path -cnotmatch '^[Cc]:\\') {
        throw 'Host stage executable requires an absolute C: path and an exact SHA-256.'
    }
    $full = Assert-WdPathWithoutReparse -Path $Path -TrustedRoot 'C:\' -ExpectedType Leaf
    if (-not $full.Equals($Path, [StringComparison]::OrdinalIgnoreCase) -or
        [IO.Path]::GetExtension($full) -ine '.exe') {
        throw 'Host stage executable must use its canonical .exe path.'
    }
    $stream = [IO.File]::Open($full, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    try {
        $openedPath = [WaggleDance.WdManualApprovalFileV1]::FinalPath($stream.SafeFileHandle)
        if (-not $openedPath.StartsWith('\\?\', [StringComparison]::Ordinal) -or
            -not $openedPath.Substring(4).Equals($full, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Host stage executable opened handle differs from its checked path.'
        }
        if ((Get-FileHash -InputStream $stream -Algorithm SHA256).Hash -cne $ExpectedSha256) {
            throw 'Host stage executable SHA-256 differs from independent trust.'
        }
        return $stream
    }
    catch {
        $stream.Dispose()
        throw
    }
}

function Initialize-WdHostBundleStage {
    param(
        [Parameter(Mandatory)] [string] $Root,
        [Parameter(Mandatory)] [string] $HostConfigPath,
        [Parameter(Mandatory)] [string] $MachineRoot,
        [Parameter(Mandatory)] [string] $BundleStore,
        [pscustomobject] $HostTrust = $null
    )

    $fleetPath = Join-Path $Root 'wd-fleet.json'
    $supervisorPath = Join-Path $Root 'wd_supervisor_loop.json'
    $templates = @{
        FleetBytes = [IO.File]::ReadAllBytes($fleetPath)
        SupervisorBytes = [IO.File]::ReadAllBytes($supervisorPath)
    }
    $rendered = ConvertTo-WdHostBundleFiles @templates -HostConfigPath $HostConfigPath
    if (-not $rendered.ConfigSha256) {
        throw 'The explicitly selected host configuration is missing.'
    }
    if (-not $MachineRoot.Equals($rendered.Paths['machine_root'], [StringComparison]::OrdinalIgnoreCase) -or
        -not $BundleStore.Equals($rendered.Paths['bundle_store'], [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The stage machine root and bundle store must match the host configuration.'
    }

    if ($null -ne $HostTrust) {
        foreach ($pair in @(
                @('primary_repo_root', 'SourceRoot'),
                @('git_executable', 'GitPath'),
                @('bridge_python_executable', 'PythonPath')
            )) {
            $path = [string]$rendered.Paths[$pair[0]]
            if (-not $path.Equals([string]$HostTrust.PSObject.Properties[$pair[1]].Value, [StringComparison]::OrdinalIgnoreCase)) {
                throw "The host layout does not match independent trust for '$($pair[0])'."
            }
        }
        $gitPin = Open-WdHostStageExecutable -Path $HostTrust.GitPath -ExpectedSha256 $HostTrust.GitSha256
        $gitPin.Dispose()
        $buildPython = Resolve-WdBridgePythonExecutable -ConfiguredPath $HostTrust.PythonPath
        if ($buildPython.Sha256 -cne $HostTrust.PythonSha256) {
            throw 'Bridge Python SHA-256 differs from independent trust.'
        }
        $runtimePython = $buildPython
    } else {
        # The archive supplies the executable authority. The local file can only
        # locate equal executable bytes and never chooses the build interpreter.
        $legacyFleet = [Text.Encoding]::UTF8.GetString($templates.FleetBytes).TrimStart([char]0xFEFF) |
            ConvertFrom-Json -ErrorAction Stop
        $buildPython = Resolve-WdBridgePythonExecutable -ConfiguredPath $legacyFleet.bridge_python.executable
        $runtimePython = Resolve-WdBridgePythonExecutable -ConfiguredPath $rendered.Paths['bridge_python_executable']
        if ($buildPython.Sha256 -cne $runtimePython.Sha256) {
            throw 'Relocated bridge Python differs from the executable selected by the committed fleet.'
        }

        $legacyGit = Assert-WdPathWithoutReparse -Path $legacyFleet.git_executable -TrustedRoot 'C:\' -ExpectedType Leaf
        $runtimeGit = Assert-WdPathWithoutReparse -Path $rendered.Paths['git_executable'] -TrustedRoot 'C:\' -ExpectedType Leaf
        if ((Get-FileHash -LiteralPath $legacyGit -Algorithm SHA256).Hash -cne
            (Get-FileHash -LiteralPath $runtimeGit -Algorithm SHA256).Hash) {
            throw 'Relocated Git differs from the executable selected by the committed fleet.'
        }
    }

    # The caller hashes these private scratch copies before publishing a bundle.
    [IO.File]::WriteAllBytes($fleetPath, $rendered.FleetBytes)
    [IO.File]::WriteAllBytes($supervisorPath, $rendered.SupervisorBytes)
    [pscustomobject]@{
        ConfigSha256 = $rendered.ConfigSha256
        BuildPython = $buildPython
        RuntimePython = $runtimePython
    }
}

function Assert-WdHostConfigManifestBinding {
    param(
        [Parameter(Mandatory)] [pscustomobject] $Manifest,
        [AllowEmptyString()] [string] $ConfigSha256 = '',
        [AllowEmptyString()] [string] $TrustSha256 = ''
    )

    $storedTrust = $Manifest.PSObject.Properties['host_trust_sha256']
    if ($TrustSha256 -ceq '') {
        if ($null -ne $storedTrust) {
            throw 'This staged bundle requires its original independent host trust record.'
        }
    } elseif ($TrustSha256 -cnotmatch '^[0-9a-f]{64}$' -or
        $null -eq $storedTrust -or $storedTrust.Value -isnot [string] -or $storedTrust.Value -cne $TrustSha256) {
        throw 'The staged bundle host trust hash differs.'
    }
    $stored = $Manifest.PSObject.Properties['host_config_sha256']
    if ($ConfigSha256 -ceq '') {
        if ($null -ne $stored) {
            throw 'This staged bundle requires its original host configuration.'
        }
        return
    }
    if ($ConfigSha256 -cnotmatch '^[0-9a-f]{64}$' -or
        $null -eq $stored -or $stored.Value -isnot [string] -or $stored.Value -cne $ConfigSha256) {
        throw 'The staged bundle host configuration hash differs.'
    }
}

function Get-RelativeFileHashMap {
    param([Parameter(Mandatory)] [string] $Root)
    $result = [ordered]@{}
    foreach ($file in @(
            Get-ChildItem -LiteralPath $Root -File |
                Where-Object { $_.Name -ne 'deployment-manifest.json' } |
                Sort-Object Name
        )) {
        $result[$file.Name] = (
            Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256
        ).Hash.ToUpperInvariant()
    }
    return $result
}

function Invoke-GitCapture {
    param(
        [Parameter(Mandatory)] [string] $Worktree,
        [Parameter(Mandatory)] [string[]] $ArgumentList,
        [string] $Executable = 'git',
        [string] $ExpectedExecutableSha256 = ''
    )

    $gitPin = $null
    if ($ExpectedExecutableSha256 -cne '') {
        $gitPin = Open-WdHostStageExecutable -Path $Executable -ExpectedSha256 $ExpectedExecutableSha256
    }
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $output = @(& $Executable -C $Worktree @ArgumentList 2>&1)
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
        if ($null -ne $gitPin) { $gitPin.Dispose() }
    }
    return [pscustomobject]@{
        ExitCode = $exitCode
        Output = @($output)
        Text = (@($output | ForEach-Object { [string]$_ }) -join "`n").Trim()
    }
}

function New-ForwardingWrapper {
    param(
        [Parameter(Mandatory)] [string] $Target,
        [Parameter(Mandatory)] [string] $ExpectedHash,
        [Parameter(Mandatory)] [string] $ExpectedManifestHash,
        [Parameter(Mandatory)]
        [ValidateSet('fleet', 'agent', 'tools', 'supervisor', 'grok', 'library')]
        [string] $WrapperKind,
        [string] $FixedAgent = '',
        [string] $ExpectedFinalCommit = '',
        [string] $ExpectedFinalManifestHash = ''
    )

    $parameterBlock = switch ($WrapperKind) {
        'library' { 'param()' }
        'grok' {
@'
param([string] $PromptPath = '', [string] $TaskId = '', [switch] $Status,
    [string] $ExceptionPath = '', [string] $ExceptionSha256 = '',
    [switch] $ReadOnly, [switch] $Inventory, [string] $RepositoryPath = '', [string] $Commit = '',
    [ValidateRange(2, 8)] [int] $MaxRounds = 6, [string] $AcknowledgeInheritedSurface = '', [string] $RequestedBy = '')
'@
        }
        'fleet' {
@'
param(
    [string] $ManifestPath = '',
    [string] $RunId = '',
    [string] $ExternalSessionsPath = '',
    [string] $ExternalSessionsHash = '',
    [ValidateRange(10, 300)]
    [int] $HandshakeTimeoutSeconds = 90,
    [switch] $CanonicalWake,
    [switch] $SkipCliUpdate,
    [switch] $NoBridgeConversation,
    [switch] $SupervisorOff,
    [switch] $Auto,
    [switch] $Apply,
    [switch] $DryRun
)
'@
        }
        'agent' {
            $agentParameter = if (!$FixedAgent) {
@'
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-z][a-z0-9_-]{1,32}$')]
    [string] $Agent,
'@
            }
            'param(' + [Environment]::NewLine + $agentParameter + @'

    [string] $RunId = '',
    [string] $ManifestPath = '',
    [string] $HandshakeDirectory = '',
    [string] $ExpectedManifestHash = '',
    [string] $ExternalSessionsPath = '',
    [string] $ExternalSessionsHash = '',
    [switch] $DryRun,
    [switch] $CheckManagedAdmission,
    [switch] $RecoverInteractive,
    [switch] $RetireManagedAttempt,
    [string] $ReviewedJournalDigest = '',
    [string] $RetirementReason = '',
    [switch] $FreshSession,
    [string] $SupersededThreadId = '',
    [string] $FreshSessionReason = '',
    [switch] $PairedWakeControl,
    [string] $WakeFleetRecordSha256 = '',
    [string] $WakeLogGeneration = '',
    [string] $AlertThreadId = ''
)
'@
        }
        'tools' {
@'
param(
    [string] $ConfigPath = '',
    [Parameter(Mandatory)]
    [ValidatePattern('^[0-9a-f]{40}$')]
    [string] $Generation,
    [switch] $ValidateOnly,
    [string] $AlertThreadId = ''
)
'@
        }
        'supervisor' {
@'
param(
    [switch] $Apply,
    [switch] $BridgeWorkersOnly,
    [string] $ConfigPath = '',
    [string] $LogPath = ''
)
'@
        }
    }

    $targetInvocation = if ($WrapperKind -ceq 'fleet') {
@'
if ($Auto -and ($Apply -or $DryRun)) {
    throw 'Auto cannot be combined with Apply or DryRun'
}
$targetParameters = @{}
foreach ($key in $PSBoundParameters.Keys) {
    if ($key -notin @('Auto', 'Apply', 'DryRun')) {
        $targetParameters[$key] = $PSBoundParameters[$key]
    }
}
function Test-WdWrapperAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    try {
        $principal = New-Object Security.Principal.WindowsPrincipal($identity)
        return $principal.IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator
        )
    }
    finally {
        $identity.Dispose()
    }
}
function ConvertTo-WdSingleQuotedLiteral {
    param([AllowEmptyString()] [string] $Value)
    return "'" + $Value.Replace("'", "''") + "'"
}
function Read-WdWrapperPinnedText {
    param([string] $Path, [string] $ExpectedHash)

    if ($ExpectedHash -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw "WD reboot bundle has no exact SHA-256 for $Path"
    }
    if (([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "WD reboot pinned input is a reparse point: $Path"
    }
    $bytes = [IO.File]::ReadAllBytes($Path)
    $digest = [Security.Cryptography.SHA256]::Create()
    try {
        $actual = [BitConverter]::ToString($digest.ComputeHash($bytes)).Replace('-', '')
    }
    finally {
        $digest.Dispose()
    }
    if ($actual -cne $ExpectedHash.ToUpperInvariant()) {
        throw "WD reboot bundle integrity mismatch for $Path"
    }
    return [Text.Encoding]::UTF8.GetString($bytes).TrimStart([char]0xFEFF)
}
function Read-WdWrapperPinnedJson {
    param([string] $Path, [string] $ExpectedHash)
    return Read-WdWrapperPinnedText $Path $ExpectedHash | ConvertFrom-Json -ErrorAction Stop
}
if ($Auto -and -not (Test-WdWrapperAdministrator)) {
    # Supervisor OFF is standing: WD-Supervisor stays exactly Disabled, so after the one elevated
    # restore below, this non-elevated process starts four supervised watchers and Tools through
    # one run of the installed wd_supervisor.ps1 (WdBridgeLimitedBootstrap.ps1). Verify and load
    # that helper first, so a bad bundle refuses before any elevation.
    $wdBridgeBundleRoot = Split-Path -Parent $manifestPath
    $wdBridgeHelper = Join-Path $wdBridgeBundleRoot 'WdBridgeLimitedBootstrap.ps1'
    $wdBridgeManifest = Read-WdWrapperPinnedJson -Path $manifestPath -ExpectedHash $env:WD_REBOOT_EXPECTED_MANIFEST_HASH
    $wdBridgeFleetManifest = Join-Path $wdBridgeBundleRoot 'wd-fleet.json'
    $wdBridgeSupervisorConfig = Join-Path $wdBridgeBundleRoot 'wd_supervisor_loop.json'
    $requestedFleetManifest = [string]$targetParameters['ManifestPath']
    if ($requestedFleetManifest -and
        -not [IO.Path]::GetFullPath($requestedFleetManifest).Equals(
            $wdBridgeFleetManifest, [StringComparison]::OrdinalIgnoreCase
        )) {
        throw 'automatic fleet restore requires its bundled wd-fleet.json'
    }
    $wdFleetHash = [string]$wdBridgeManifest.files.'wd-fleet.json'
    $wdSupervisorHash = [string]$wdBridgeManifest.files.'wd_supervisor_loop.json'
    $wdBridgeFleet = Read-WdWrapperPinnedJson -Path $wdBridgeFleetManifest -ExpectedHash $wdFleetHash
    [void](Read-WdWrapperPinnedJson -Path $wdBridgeSupervisorConfig -ExpectedHash $wdSupervisorHash)
    $targetParameters['ManifestPath'] = $wdBridgeFleetManifest
    # Keep the same handshake generation in the Limited wrapper and both elevated calls.
    if (-not $targetParameters['RunId']) {
        $stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ', [Globalization.CultureInfo]::InvariantCulture)
        $targetParameters['RunId'] = 'wd-reboot-{0}-{1}' -f $stamp, [Guid]::NewGuid().ToString('N')
    }
    if (
        -not (Test-Path -LiteralPath $wdBridgeHelper -PathType Leaf) -or
        (Get-FileHash -LiteralPath $wdBridgeHelper -Algorithm SHA256).Hash -cne
            [string]$wdBridgeManifest.files.'WdBridgeLimitedBootstrap.ps1'
    ) {
        throw "WD reboot bundle integrity mismatch for $wdBridgeHelper"
    }
    . $wdBridgeHelper
    # Optional worker lanes (Grok Build, Antigravity) open last, from this non-elevated process.
    # Verify and load their library now, so a bad bundle refuses before any elevation.
    $wdWorkerLanes = Join-Path $wdBridgeBundleRoot 'WdWorkerLanes.ps1'
    if (
        -not (Test-Path -LiteralPath $wdWorkerLanes -PathType Leaf) -or
        (Get-FileHash -LiteralPath $wdWorkerLanes -Algorithm SHA256).Hash -cne
            [string]$wdBridgeManifest.files.'WdWorkerLanes.ps1'
    ) {
        throw "WD reboot bundle integrity mismatch for $wdWorkerLanes"
    }
    . $wdWorkerLanes
    foreach ($name in 'WdWakePublisherLifecycle.ps1', 'WdWakePublisherRetirement.ps1', 'WdWakeRestoreChannel.ps1') {
        $library = Read-WdWrapperPinnedText (Join-Path $wdBridgeBundleRoot $name) $wdBridgeManifest.files.$name
        . ([scriptblock]::Create($library))
    }
    # A slow restore may outlive another launch. Compare the observed owner under
    # the retirement lock before asking a previous publisher to stop.
    $wdHandshakeRoot = [string]$wdBridgeFleet.handshake_root
    $wdHasHandshakeRoot = $true
    try { [void][IO.File]::GetAttributes($wdHandshakeRoot) }
    catch [IO.FileNotFoundException] { $wdHasHandshakeRoot = $false }
    catch [IO.DirectoryNotFoundException] { $wdHasHandshakeRoot = $false }
    $wdObservedOwner = if (!$CanonicalWake -and $wdHasHandshakeRoot) { Get-WdWakePublisherOwner -HandshakeRoot $wdHandshakeRoot }
    $elevationHost = [IO.Path]::Combine(
        [Environment]::SystemDirectory,
        'WindowsPowerShell',
        'v1.0',
        'powershell.exe'
    )
    if (-not (Test-Path -LiteralPath $elevationHost -PathType Leaf)) {
        throw "stable Windows PowerShell elevation host is missing: $elevationHost"
    }
    $commandParts = New-Object 'System.Collections.Generic.List[string]'
    [void]$commandParts.Add('&')
    [void]$commandParts.Add((ConvertTo-WdSingleQuotedLiteral -Value $PSCommandPath))
    foreach ($name in @('ManifestPath', 'RunId', 'ExternalSessionsPath', 'ExternalSessionsHash')) {
        if ($targetParameters.ContainsKey($name)) {
            [void]$commandParts.Add("-$name")
            [void]$commandParts.Add((ConvertTo-WdSingleQuotedLiteral -Value ([string]$targetParameters[$name])))
        }
    }
    if ($targetParameters.ContainsKey('HandshakeTimeoutSeconds')) {
        [void]$commandParts.Add('-HandshakeTimeoutSeconds')
        [void]$commandParts.Add(([int]$targetParameters['HandshakeTimeoutSeconds']).ToString(
            [Globalization.CultureInfo]::InvariantCulture
        ))
    }
    if ([bool]$targetParameters['SkipCliUpdate']) {
        [void]$commandParts.Add('-SkipCliUpdate')
    }
    if ($CanonicalWake) { [void]$commandParts.Add('-CanonicalWake') }
    if ([bool]$targetParameters['NoBridgeConversation']) {
        [void]$commandParts.Add('-NoBridgeConversation')
    }
    if ([bool]$targetParameters['SupervisorOff']) {
        [void]$commandParts.Add('-SupervisorOff')
    }
    $elevationLogRoot = Join-Path (
        Split-Path -Parent $PSCommandPath
    ) 'wd-reboot-runtime\elevated-auto'
    if (-not (Test-Path -LiteralPath $elevationLogRoot)) {
        [void](New-Item -ItemType Directory -Path $elevationLogRoot -Force)
    }
    $elevationLogRootItem = Get-Item -LiteralPath $elevationLogRoot -Force
    if (
        -not $elevationLogRootItem.PSIsContainer -or
        ($elevationLogRootItem.Attributes -band [IO.FileAttributes]::ReparsePoint)
    ) {
        throw "automatic restore log root is not a trusted directory: $elevationLogRoot"
    }
    $elevationLogPath = Join-Path $elevationLogRoot (
        'auto-{0}-{1}-{2}.log' -f
            [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffZ'),
            $PID,
            [Guid]::NewGuid().ToString('N')
    )
    $wdChannel = New-WdWakeRestoreChannel
    # Cold builds on private copies of the ~230 MB log took up to 150 s.
    # The publisher gets twice that budget, independently of lane handshakes.
    $wdFirstPublicationTimeoutMs = 300000
    $wdContextTimeoutMs = $HandshakeTimeoutSeconds * 1000
    # After flushing the context, the child also waits for parent-side context
    # validation, publisher handoff (1 s lock, 10 s retirement) and acknowledgement.
    $wdReadyFrameTimeoutMs = $wdContextTimeoutMs + $wdFirstPublicationTimeoutMs + 30000
    $restoreCommand = $commandParts -join ' '
    $loggedCommand = @(
        '$ErrorActionPreference = ''Stop''',
        '$restoreExitCode = 0',
        '$transcriptStarted = $false',
        'try {',
        ("  Start-Transcript -LiteralPath {0} -Force | Out-Null" -f
            (ConvertTo-WdSingleQuotedLiteral -Value $elevationLogPath)),
        '  $transcriptStarted = $true',
        "  Write-Host 'Running byte-inert fleet preflight before automatic restore...'",
        ("  {0} -DryRun" -f $restoreCommand),
        "  Write-Host 'Preflight passed; applying the verified fleet restore...'",
        ('  $global:WdLimitedPublisherRunId = {0}' -f (ConvertTo-WdSingleQuotedLiteral $targetParameters['RunId'])),
        ('  $global:WdLimitedRestoreChannel = @{{ RunId=$global:WdLimitedPublisherRunId; Name={0}; ParentProcessId={1}; TimeoutMilliseconds={2}; ReadyFrameTimeoutMilliseconds={3} }}' -f
            (ConvertTo-WdSingleQuotedLiteral $wdChannel.Name), $PID, $wdContextTimeoutMs, $wdReadyFrameTimeoutMs),
        ("  {0} -Apply" -f $restoreCommand),
        '}',
        'catch {',
        '  $restoreExitCode = 1',
        '  [Console]::Error.WriteLine(($_ | Out-String))',
        '}',
        'finally {',
        '  if ($transcriptStarted) { Stop-Transcript | Out-Null }',
        '}',
        'exit $restoreExitCode'
    ) -join [Environment]::NewLine
    $encodedCommand = [Convert]::ToBase64String(
        [Text.Encoding]::Unicode.GetBytes($loggedCommand)
    )
    Write-Host 'Automatic restore needs Administrator rights for Task Scheduler; requesting one UAC elevation...' -ForegroundColor Yellow
    $wdPublisher = $null
    $wdCanonicalReason = if ($CanonicalWake) { 'operator_selected' }
    $wdWakePins = @{}
    $elevated = $null
    try {
        try {
            $elevated = Start-Process `
                -FilePath $elevationHost `
                -Verb RunAs `
                -ArgumentList @(
                    '-NoLogo',
                    '-NoProfile',
                    '-ExecutionPolicy', 'Bypass',
                    '-EncodedCommand', $encodedCommand
                ) `
                -WindowStyle Hidden `
                -PassThru `
                -ErrorAction Stop
        } catch {
            throw "automatic Administrator elevation was declined or failed: $($_.Exception.Message)"
        }
        $null = $elevated.Handle
        Write-Host "Administrator restore started; progress log: $elevationLogPath"
        # This Limited process writes the run's generation, fleet and context
        # records from the checked frame into its own fixed run directory.
        $wdContextHash = Receive-WdWakeRestoreChildContext -Channel $wdChannel -Child $elevated `
            -FleetDirectory (Join-Path $wdHandshakeRoot $targetParameters['RunId']) -FleetRunId $targetParameters['RunId'] `
            -TimeoutMilliseconds $wdContextTimeoutMs
        if ($wdContextHash) {
            [void](Read-WdWrapperPinnedJson -Path $manifestPath -ExpectedHash $env:WD_REBOOT_EXPECTED_MANIFEST_HASH)
            $wdBridgeFleet = Read-WdWrapperPinnedJson -Path $wdBridgeFleetManifest -ExpectedHash $wdFleetHash
            $wdBridgeSupervisor = Read-WdWrapperPinnedJson -Path $wdBridgeSupervisorConfig -ExpectedHash $wdSupervisorHash
            $wdFleetDirectory = Join-Path $wdHandshakeRoot $targetParameters['RunId']
            $wdContextPath = Join-Path $wdFleetDirectory 'wake-supervised-watchers.json'
            $wdContext = Read-WdWakePublisherJson $wdContextPath 65536 $wdContextHash
            if ($wdContext.schema -cne 'wd.supervised-wake.v1' -or
                $wdContext.fleet_run_id -cne $targetParameters['RunId'] -or
                $wdContext.fleet_directory -ine $wdFleetDirectory -or
                $wdContext.log_generation -cne (Get-WdWakePublisherGeneration $wdFleetDirectory $targetParameters['RunId'])) {
                throw 'Restore context does not match the selected fleet run and log generation'
            }
            # Only the lifecycle's typed result may downgrade an owned publisher.
            # The wrapper separately validates this run's pinned inputs and cancellation.
            $wdAvailabilityReason = {
                param($result, [bool]$afterNativeLaunch)
                if ($result.CanonicalEligible -isnot [bool] -or !$result.CanonicalEligible) { return }
                switch -CaseSensitive ($result.State) {
                    'failed' { return 'coverage_failed' }
                    'exited' { return 'publisher_exited' }
                    'pending' { if ($afterNativeLaunch) { return 'readiness_lost' }; return 'publication_timeout' }
                }
            }
            if (!$wdCanonicalReason) {
                $wdPublisher = Start-WdWakePublisherAfterRetirement -HandshakeRoot $wdHandshakeRoot `
                    -BundleRoot $wdBridgeBundleRoot -ExpectedManifestHash $env:WD_REBOOT_EXPECTED_MANIFEST_HASH `
                    -FleetDirectory $wdFleetDirectory `
                    -LogPath (Join-Path $wdBridgeFleet.runtime_root 'shared/events.jsonl') `
                    -ObservedOwner $wdObservedOwner -RetireTimeoutMilliseconds 10000 -LockTimeoutMilliseconds 1000
                if ($wdPublisher.State -ceq 'busy') { $wdCanonicalReason = 'publisher_busy' }
                elseif ($wdPublisher.State -ceq 'retirement_pending') { $wdCanonicalReason = 'retirement_pending' }
                elseif ($wdPublisher.State -cne 'started' -or !$wdPublisher.Session) {
                    throw "Wake publisher handoff $($wdPublisher.State): $($wdPublisher.Detail)"
                } else {
                    $wdReady = Wait-WdWakePublisherReady -Session $wdPublisher.Session -TimeoutMilliseconds $wdFirstPublicationTimeoutMs
                    $wdCanonicalReason = & $wdAvailabilityReason $wdReady $false
                    if (!$wdCanonicalReason -and ($wdReady.State -cne 'ready' -or $wdReady.Boundary.log.generation -cne $wdContext.log_generation)) {
                        throw "Wake index readiness failed for selected generation: $($wdReady.State) $($wdReady.Detail)"
                    }
                }
            }
            # The Limited parent records canonical routing once. All resulting choices
            # still require the authenticated child, context and matching generation.
            $wdRouteStatus = @{FleetDirectory=$wdFleetDirectory; FleetRunId=$targetParameters['RunId']; LogGeneration=$wdContext.log_generation}
            $wdCheckStop = {
                $marker = Invoke-WdWakePublisherStopMarker @{
                    Bundle=$wdBridgeBundleRoot; Directory=$wdFleetDirectory; RunId=$wdContext.fleet_run_id
                    LeaseHash=(Get-WdWakePublisherPin $wdBridgeManifest 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1')
                    GuardHash=(Get-WdWakePublisherPin $wdBridgeManifest 'tools-bootstrap/tools/wd_wake_guard.ps1')
                }
                try { [void][IO.File]::GetAttributes($marker); throw 'Fleet stop requested before wake routing' }
                catch [IO.FileNotFoundException] { }
            }
            $wdValidateRun = {
                [void](Read-WdWrapperPinnedJson -Path $manifestPath -ExpectedHash $env:WD_REBOOT_EXPECTED_MANIFEST_HASH)
                $current = Read-WdWakePublisherJson $wdContextPath 65536 $wdContextHash
                if ($current.fleet_run_id -cne $targetParameters['RunId'] -or $current.fleet_directory -ine $wdFleetDirectory -or
                    $current.log_generation -cne (Get-WdWakePublisherGeneration $wdFleetDirectory $current.fleet_run_id) -or
                    $current.fleet_record_sha256 -cnotmatch '\A[0-9A-Fa-f]{64}\z') { throw 'Wake restore identity or generation changed' }
                $fleet = Read-WdWakePublisherJson (Join-Path $wdFleetDirectory 'wake-fleet.json') 65536 $current.fleet_record_sha256
                if ($fleet.schema -cne 'wd.wake-fleet.v1' -or $fleet.fleet_run_id -cne $current.fleet_run_id) {
                    throw 'Wake fleet record no longer matches the restore identity'
                }
                & $wdCheckStop
            }
            if ($wdCanonicalReason) {
                & $wdValidateRun
                Write-WdWakeCanonicalRoute @wdRouteStatus -Reason $wdCanonicalReason
                Write-Warning "Using canonical wake routing for this run ($wdCanonicalReason)."
            }
            Initialize-WdWakeNativeLocks -Fleet $wdBridgeFleet
            & $wdCheckStop
            Confirm-WdWakeRestoreReady -Channel $wdChannel -CanonicalWake:([bool]$wdCanonicalReason)
        }
        $restoreWatch = [Diagnostics.Stopwatch]::StartNew()
        while (-not $elevated.WaitForExit(30000)) {
            Write-Host ("Restore still running; elapsed={0}s; log={1}" -f
                [int]$restoreWatch.Elapsed.TotalSeconds, $elevationLogPath)
            $lastProgress = @(Get-Content -LiteralPath $elevationLogPath -Tail 8 -ErrorAction SilentlyContinue |
                Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) } | Select-Object -Last 1)
            if ($lastProgress.Count) {
                $line = [string]$lastProgress[0]
                Write-Host ('  ' + $line.Substring(0, [Math]::Min(500, $line.Length)))
            }
        }
        $elevated.WaitForExit()
        $elevated.Refresh()
        if ([int]$elevated.ExitCode -ne 0) {
            Write-Host "Elevated restore failure log: $elevationLogPath" -ForegroundColor Yellow
            if (Test-Path -LiteralPath $elevationLogPath -PathType Leaf) {
                Get-Content -LiteralPath $elevationLogPath -Tail 120 |
                    ForEach-Object { Write-Host ([string]$_) }
            }
            throw (
                "elevated automatic restore failed with exit code {0}; log={1}" -f
                    [int]$elevated.ExitCode,
                    $elevationLogPath
            )
        }
        Write-Host "Elevated restore log: $elevationLogPath"
        if (!$wdContextHash) { throw 'Elevated restore exited without supplying a supervised watcher context' }
        [void](Read-WdWrapperPinnedJson -Path $manifestPath -ExpectedHash $env:WD_REBOOT_EXPECTED_MANIFEST_HASH)
        $wdBridgeFleet = Read-WdWrapperPinnedJson -Path $wdBridgeFleetManifest -ExpectedHash $wdFleetHash
        $wdBridgeSupervisor = Read-WdWrapperPinnedJson -Path $wdBridgeSupervisorConfig -ExpectedHash $wdSupervisorHash
        if (!$wdCanonicalReason) {
            $wdCurrent = Wait-WdWakePublisherReady -Session $wdPublisher.Session -TimeoutMilliseconds 0
            $reason = & $wdAvailabilityReason $wdCurrent $true
            if ($reason -ceq 'readiness_lost' -and $wdCurrent.Rebuilding -is [bool] -and $wdCurrent.Rebuilding) {
                # This same owned session already committed a verified boundary for the native launch.
                # Supervised watchers retain their lease and canonical cursor while the next boundary builds.
                & $wdValidateRun
                $wdWakePins = @{WakeWatcherContextPath=$wdContextPath; WakeWatcherContextSha256=$wdContextHash}
            } elseif ($reason) {
                $wdCanonicalReason = $reason
                & $wdValidateRun
                Write-WdWakeCanonicalRoute @wdRouteStatus -Route mixed -Reason $reason
                Write-Warning "Native wake launched with indexed routing. Supervised bootstrap uses canonical routing ($reason)."
            } elseif ($wdCurrent.State -cne 'ready' -or $wdCurrent.Boundary.log.generation -cne $wdContext.log_generation) {
                throw 'Wake publisher lost readiness before supervised bootstrap'
            } else {
                $wdWakePins = @{WakeWatcherContextPath=$wdContextPath; WakeWatcherContextSha256=$wdContextHash}
            }
        }
        if ($wdCanonicalReason) { & $wdValidateRun }
        Write-Host 'Starting four supervised bridge watchers and Tools from this non-elevated wrapper (Supervisor OFF); native Lead owns its session producer...'
        $wdBridgeResult = Invoke-WdBridgeWrapperBootstrap `
            -BundleRoot $wdBridgeBundleRoot `
            -FleetManifest $wdBridgeFleet `
            -SupervisorConfig $wdBridgeSupervisor `
            @wdWakePins `
            -SupervisorScript (Join-Path (Split-Path -Parent $PSCommandPath) 'wd_supervisor.ps1') `
            -HostPath $elevationHost
        Write-Host ($wdBridgeResult | ConvertTo-Json -Depth 6 -Compress)
        if (-not [bool]$wdBridgeResult.ok) {
            throw ('Bridge Limited bootstrap refused at stage {0}: {1}' -f
                [string]$wdBridgeResult.stage, (@($wdBridgeResult.reasons) -join '; '))
        }
    } catch {
        $failure = $_
        if (!$wdPublisher -or $wdPublisher.State -cne 'started' -or !$wdPublisher.Session) { throw $failure }
        try {
            $closed = Close-WdWakePublisherOwner -HandshakeRoot $wdHandshakeRoot -Session $wdPublisher.Session `
                -TimeoutMilliseconds 10000 -LockTimeoutMilliseconds 1000
            if (!$closed.Recorded) { Write-Warning "Wake publisher cleanup: $($closed.State), retirement unconfirmed" }
        } catch { Write-Warning "Wake publisher cleanup failed: $($_.Exception.Message)" }
        throw $failure
    } finally {
        $wdChannel.Pipe.Dispose()
        if ($elevated) { $elevated.Dispose() }
    }
    Write-Host 'Fleet restore complete: four supervised watchers and Tools are process-current (native Lead producer and responsiveness not certified); WD-Supervisor untouched (Disabled).' -ForegroundColor Green
    # The core restore succeeded. A worker lane that cannot open is named below and never fails
    # the restore; nothing waits for a worker lane.
    try {
        foreach ($wdWorkerLine in @(
                Open-WdWorkerLanes `
                    -BundleRoot $wdBridgeBundleRoot `
                    -ExpectedManifestHash $env:WD_REBOOT_EXPECTED_MANIFEST_HASH `
                    -HostPath $elevationHost
            )) {
            Write-Host ([string]$wdWorkerLine)
        }
    }
    catch {
        Write-Warning ('Worker lanes were not opened: ' + $_.Exception.Message)
    }
    # The Mind owner starts in its own tab too (no manual steps at boot); it never fails the restore.
    Write-Host ([string](Open-WdMindOwner `
            -BundleRoot $wdBridgeBundleRoot `
            -ExpectedManifestHash $env:WD_REBOOT_EXPECTED_MANIFEST_HASH `
            -HostPath $elevationHost))
    # Optional UI in the original limited session, only after successful Auto restore.
    try {
        $quotaName = 'start-wd-quota-cockpit.ps1'
        $quotaPath = Join-Path $wdBridgeBundleRoot $quotaName
        [void](Read-WdWrapperPinnedText $quotaPath $wdBridgeManifest.files.$quotaName)
        $quotaParams = @{
            ExpectedManifestHash = $env:WD_REBOOT_EXPECTED_MANIFEST_HASH
            RunId = $targetParameters['RunId']
        }
        if (& $quotaPath @quotaParams -CheckOnly) {
            $port = Get-WdWorkerLanePorts -Override @{}
            $terminal = [string](& $port.ResolveApplication 'wt.exe')
            if (!$terminal) {
                Write-Warning 'Quota cockpit was not opened: Windows Terminal was not found.'
                return
            }
            $quotaArgs = @(
                '-w', 'wd-quota', 'new-tab', '--title', 'WD Quota', '--suppressApplicationTitle',
                '-d', $wdBridgeBundleRoot, $elevationHost, '-NoProfile', '-File', $quotaPath,
                '-ExpectedManifestHash', $quotaParams.ExpectedManifestHash, '-RunId', $quotaParams.RunId
            )
            & $port.StartTab $terminal (Join-WdWorkerTerminalArguments -Arguments $quotaArgs)
            Write-Host 'Quota cockpit: window requested.'
        }
    }
    catch {
        Write-Warning ('Quota cockpit was not opened: ' + $_.Exception.Message)
    }
    return
}
if ($Auto) {
    # Supervisor OFF is standing: an elevated -Auto has no Limited context in which to start the
    # four supervised watchers and Tools, and it never starts WD-Supervisor for them.
    throw ('Supervisor OFF: an elevated -Auto cannot start the four supervised watchers and Tools. Run -Auto ' +
        'from a non-elevated PowerShell: it elevates once for the fleet restore, then starts them from ' +
        'that Limited wrapper. Nothing was changed.')
}
else {
    if ($Apply) { $targetParameters['Apply'] = $true }
    if ($DryRun) { $targetParameters['DryRun'] = $true }
    & $target @targetParameters
}
'@
    } elseif ($WrapperKind -ceq 'library') {
        '. $target'
    } elseif ($WrapperKind -ceq 'grok') {
@'
& $target @PSBoundParameters
# The bundle script exits only when IT is the process's -File target, so through this launcher
# a failed or deferred consultation used to exit 0. When this launcher is the -File target, it
# exits with the bundle's code the same way: 0 answered or a successful status, 1 failed,
# 2 deferred or blocked. Any other caller (&, a dot-source, -Command) is never exited; the
# code stays in $LASTEXITCODE.
$wdGrokExitCode = $global:LASTEXITCODE
$wdProcessArguments = [Environment]::GetCommandLineArgs()
$wdIsFileTarget = $false
for ($wdIndex = 1; $wdIndex -lt $wdProcessArguments.Count - 1; $wdIndex++) {
    if ($wdProcessArguments[$wdIndex] -match '^[-/](?i:f|fi|fil|file)$') {
        try {
            $wdIsFileTarget = [IO.Path]::GetFullPath($wdProcessArguments[$wdIndex + 1]) -ieq [IO.Path]::GetFullPath($PSCommandPath)
        } catch {
            $wdIsFileTarget = $false
        }
        break
    }
}
if ($wdIsFileTarget) { exit $wdGrokExitCode }
'@
    } elseif ($FixedAgent) {
        $escapedAgent = $FixedAgent.Replace("'", "''")
@"
`$targetParameters = @{}
foreach (`$key in `$PSBoundParameters.Keys) {
    `$targetParameters[`$key] = `$PSBoundParameters[`$key]
}
`$targetParameters['Agent'] = '$escapedAgent'
& `$target @targetParameters
"@
    } else {
        '& $target @PSBoundParameters'
    }
    $targetExpression = "'" + $Target.Replace("'", "''") + "'"
    if ($Target -cmatch '[^\x00-\x7F]') {
        # Windows PowerShell reads BOM-less scripts in its ANSI code page.
        # Keep the generated target expression ASCII while preserving the path.
        $encodedTarget = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Target))
        $targetExpression = "[Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('$encodedTarget'))"
    }
    # A grok launcher reports 1 unless the bundle publishes a code: a check that refuses before
    # the bundle runs must not leave an in-process caller's earlier 0 in $LASTEXITCODE.
    $wrapperPreamble = if ($WrapperKind -ceq 'grok') {
@'
$global:LASTEXITCODE = 1

'@
    } else { '' }

    return @"
#requires -Version 5.1
# Generated by Deploy-WdRebootBundle.ps1 from a committed Git bundle.
[CmdletBinding()]
$parameterBlock
$wrapperPreamble`$ErrorActionPreference = 'Stop'
function Set-WdWrapperWindowsPowerShellModulePath {
    if (`$PSVersionTable.PSEdition -cne 'Desktop') { return }
    `$roots = [Collections.Generic.List[string]]::new()
    `$documents = [Environment]::GetFolderPath('MyDocuments')
    if (-not [string]::IsNullOrWhiteSpace(`$documents)) {
        [void]`$roots.Add([IO.Path]::Combine(`$documents, 'WindowsPowerShell', 'Modules'))
    }
    `$programFiles = [string]`$env:ProgramFiles
    if (-not [string]::IsNullOrWhiteSpace(`$programFiles)) {
        [void]`$roots.Add([IO.Path]::Combine(`$programFiles, 'WindowsPowerShell', 'Modules'))
    }
    [void]`$roots.Add([IO.Path]::Combine(`$PSHOME, 'Modules'))
    `$env:PSModulePath = @(`$roots) -join [IO.Path]::PathSeparator
}
Set-WdWrapperWindowsPowerShellModulePath
`$target = $targetExpression
`$manifestPath = Join-Path (Split-Path -Parent `$target) 'deployment-manifest.json'
if (-not (Test-Path -LiteralPath `$target -PathType Leaf)) {
    throw "WD reboot bundle entry point is missing: `$target"
}
if (
    -not (Test-Path -LiteralPath `$manifestPath -PathType Leaf) -or
    (Get-FileHash -LiteralPath `$manifestPath -Algorithm SHA256).Hash -cne
        '$ExpectedManifestHash'
) {
    throw "WD reboot deployment manifest integrity mismatch for `$target"
}
`$actualHash = (Get-FileHash -LiteralPath `$target -Algorithm SHA256).Hash
if (`$actualHash -cne '$ExpectedHash') {
    throw "WD reboot bundle integrity mismatch for `$target"
}
if ('$WrapperKind' -cne 'library') { `$env:WD_REBOOT_EXPECTED_MANIFEST_HASH = '$ExpectedManifestHash' }
if ('$WrapperKind' -cne 'library') {
    # The pinned final pair must match the installer's state pointer next to this launcher, or it refuses
    # loudly; no older bundle is ever tried. The pointer is a recorded operator input, not authentication.
    `$statePath = Join-Path (Split-Path -Parent `$PSCommandPath) 'WD_REBOOT_STATE_CURRENT.json'
    `$state = `$null
    try { `$state = Get-Content -LiteralPath `$statePath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop } catch { `$state = `$null }
    if (
        `$null -eq `$state -or
        [string]`$state.source_commit -cne '$ExpectedFinalCommit' -or
        [string]`$state.final_commit -cne '$ExpectedFinalCommit' -or
        [string]`$state.manifest_sha256 -cne '$ExpectedManifestHash' -or
        [string]`$state.final_manifest_sha256 -cne '$ExpectedFinalManifestHash' -or
        -not ([string]`$state.active_bundle).Equals((Split-Path -Parent `$target), [StringComparison]::OrdinalIgnoreCase)
    ) {
        throw "WD reboot state pointer `$statePath does not match this launcher's pinned final package (commit $ExpectedFinalCommit); refusing to start, and no older bundle is tried"
    }
}
$targetInvocation
"@
}

if ($HostConfigPath -cne '' -and -not $StageOnly) {
    throw 'An explicit host configuration requires -StageOnly until the portable launchers are integrated.'
}
$sourceRoot = Resolve-FullPath $PSScriptRoot
$machineFull = Resolve-FullPath $MachineRoot
$storeFull = Resolve-FullPath $BundleStore
foreach ($persistentPath in @($sourceRoot, $machineFull, $storeFull)) {
    if ([System.IO.Path]::GetPathRoot($persistentPath).TrimEnd('\') -ne 'C:') {
        throw "reboot assets must stay on persistent C: storage: $persistentPath"
    }
}
$persistentDriveRoot = [IO.Path]::GetPathRoot($machineFull)
[void](Assert-WdPathWithoutReparse `
    -Path $sourceRoot `
    -TrustedRoot $persistentDriveRoot `
    -ExpectedType Directory)
[void](Assert-WdPathWithoutReparse `
    -Path $machineFull `
    -TrustedRoot $persistentDriveRoot `
    -ExpectedType Directory `
    -AllowMissing)
[void](Assert-WdPathWithoutReparse `
    -Path $storeFull `
    -TrustedRoot $persistentDriveRoot `
    -ExpectedType Directory `
    -AllowMissing)

$hostTrust = $null
$hostTrustSha256 = ''
$gitOptions = @{}
if ($HostTrustPath -cne '' -or $ExpectedHostTrustSha256 -cne '') {
    if ($HostConfigPath -ceq '' -or $HostTrustPath -ceq '' -or $ExpectedHostTrustSha256 -ceq '') {
        throw 'Host stage trust requires an explicit host layout, trust path and independent SHA-256.'
    }
    $hostTrust = Read-WdHostStageTrust -Path $HostTrustPath -ExpectedSha256 $ExpectedHostTrustSha256
    $hostTrustSha256 = $hostTrust.Sha256
    $gitOptions = @{ Executable = $hostTrust.GitPath; ExpectedExecutableSha256 = $hostTrust.GitSha256 }
}

$gitRootProbe = Invoke-GitCapture @gitOptions `
    -Worktree $sourceRoot `
    -ArgumentList @('rev-parse', '--show-toplevel')
$gitRoot = [string]$gitRootProbe.Text
if ($gitRootProbe.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($gitRoot)) {
    throw "reboot bundle is not inside the source-of-truth Git repository: $sourceRoot"
}
$gitRoot = Resolve-FullPath ([string]$gitRoot)
$commonGitProbe = Invoke-GitCapture @gitOptions `
    -Worktree $gitRoot `
    -ArgumentList @('rev-parse', '--path-format=absolute', '--git-common-dir')
$commonGit = [string]$commonGitProbe.Text
if ($commonGitProbe.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($commonGit)) {
    throw "could not resolve Git common directory for reboot source: $gitRoot"
}
$commonGit = Resolve-FullPath $commonGit
$expectedCommonGit = if ($null -ne $hostTrust) {
    Assert-WdPathWithoutReparse -Path (Join-Path $hostTrust.SourceRoot '.git') -TrustedRoot 'C:\' -ExpectedType Directory
} else {
    Resolve-FullPath 'C:\Python\project2\.git'
}
if (-not $commonGit.Equals(
        $expectedCommonGit,
        [System.StringComparison]::OrdinalIgnoreCase
    )) {
    if ($null -ne $hostTrust) {
        throw 'Reboot source does not belong to the independently approved Git repository.'
    }
    throw "reboot source is not a worktree of C:\Python\project2: $gitRoot"
}

# The pinned bridge code package definition is data only here; its files
# join the dirty-tree gate and the exact-commit archive below.
$bridgeCodeDefinitionSourcePath = Join-Path $sourceRoot 'bridge-code-files.json'
if (-not (Test-Path -LiteralPath $bridgeCodeDefinitionSourcePath -PathType Leaf)) {
    throw "bridge code package definition is missing: $bridgeCodeDefinitionSourcePath"
}
$bridgeCodeSourceFiles = @(
    (Get-Content -LiteralPath $bridgeCodeDefinitionSourcePath -Raw |
        ConvertFrom-Json -ErrorAction Stop).python_files |
        ForEach-Object { [string]$_ }
)
if ($bridgeCodeSourceFiles.Count -lt 1) {
    throw 'bridge code package definition lists no python files'
}
$wakeLibraryFiles = [ordered]@{
    'tools/wd_wake_guard.ps1' = 'tools-bootstrap/tools/wd_wake_guard.ps1'
    'tools/wd_wake_waiter_lease.ps1' = 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
}
$bridgeCodeSourceFiles += @($wakeLibraryFiles.Keys)
$statusProbe = Invoke-GitCapture @gitOptions `
    -Worktree $gitRoot `
    -ArgumentList (@(
        'status',
        '--porcelain',
        '--',
        'ops/windows/reboot',
        '.agent-bridge/bin',
        'tools/CheckedPowerShellResult.ps1',
        'configs/bridge_identity_registry.json'
    ) + $bridgeCodeSourceFiles)
if ($statusProbe.ExitCode -ne 0) {
    throw 'git status failed for reboot sources'
}
$relativeSource = @($statusProbe.Output)
if (@($relativeSource).Count -gt 0) {
    throw 'refusing to deploy uncommitted reboot or Tools bootstrap sources'
}

$headProbe = Invoke-GitCapture @gitOptions -Worktree $gitRoot -ArgumentList @('rev-parse', 'HEAD')
$head = [string]$headProbe.Text
if ($headProbe.ExitCode -ne 0 -or $head -cnotmatch '^[0-9a-f]{40}$') {
    throw 'could not resolve the exact reboot-bundle commit'
}
if ($null -ne $hostTrust -and $head -cne $hostTrust.SourceCommit) {
    throw 'Reboot source commit differs from independent host stage trust.'
}
$branchProbe = Invoke-GitCapture @gitOptions `
    -Worktree $gitRoot `
    -ArgumentList @('branch', '--show-current')
if ($branchProbe.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($branchProbe.Text)) {
    throw 'could not resolve the reboot-bundle branch'
}
$branch = [string]$branchProbe.Text
$upstreamProbe = Invoke-GitCapture @gitOptions `
    -Worktree $gitRoot `
    -ArgumentList @('rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}')
$upstream = [string]$upstreamProbe.Text
if ($upstreamProbe.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($upstream)) {
    throw 'reboot-bundle branch has no upstream; push it before deployment'
}
$upstreamHeadProbe = Invoke-GitCapture @gitOptions `
    -Worktree $gitRoot `
    -ArgumentList @('rev-parse', '@{u}')
$upstreamHead = [string]$upstreamHeadProbe.Text
if ($upstreamHeadProbe.ExitCode -ne 0 -or $upstreamHead -cne $head) {
    throw "reboot-bundle commit is not pushed to its upstream ($upstream)"
}

$manualApprovalText = $null
if ($ManualExecutionApprovalRecordPath -cne '') {
    $manualApprovalText = Read-WdManualExecutionApprovalText -Path $ManualExecutionApprovalRecordPath
}
$rcoEnrollmentText = $null
if ($RcoEnrollmentRecordPath -cne '') {
    # Reuse the bounded C-drive, no-reparse, opened-handle-bound reader.
    $rcoEnrollmentText = Read-WdManualExecutionApprovalText -Path $RcoEnrollmentRecordPath
}

$temporaryParent = Resolve-FullPath ([IO.Path]::GetTempPath())
$materializationRoot = Assert-ChildPath `
    -Parent $temporaryParent `
    -Child (Join-Path $temporaryParent (
        'wd-reboot-head-' + [guid]::NewGuid().ToString('N')
    ))
[void](New-Item -ItemType Directory -Path $materializationRoot -ErrorAction Stop)
try {
$archivePath = Join-Path $materializationRoot 'head.zip'
$archiveProbe = Invoke-GitCapture @gitOptions `
    -Worktree $gitRoot `
    -ArgumentList (@(
        '-c', 'core.autocrlf=false',
        'archive',
        '--format=zip',
        "--output=$archivePath",
        $head,
        '--',
        'ops/windows/reboot',
        '.agent-bridge/bin',
        'tools/CheckedPowerShellResult.ps1',
        'configs/bridge_identity_registry.json'
    ) + $bridgeCodeSourceFiles)
if (
    $archiveProbe.ExitCode -ne 0 -or
    -not (Test-Path -LiteralPath $archivePath -PathType Leaf)
) {
    throw "could not materialize exact reboot inputs from commit $head"
}
$archiveRoot = Join-Path $materializationRoot 'tree'
Expand-Archive `
    -LiteralPath $archivePath `
    -DestinationPath $archiveRoot `
    -Force

$materializedRebootRoot = Join-Path $archiveRoot 'ops\windows\reboot'
$toolsBootstrapSource = Join-Path $archiveRoot '.agent-bridge\bin'
$identityRegistrySource = Join-Path (
    Join-Path $archiveRoot 'configs'
) 'bridge_identity_registry.json'
foreach ($materializedPath in @(
        $materializedRebootRoot,
        $toolsBootstrapSource
    )) {
    if (-not (Test-Path -LiteralPath $materializedPath -PathType Container)) {
        throw "commit archive is missing required directory: $materializedPath"
    }
}
if (-not (Test-Path -LiteralPath $identityRegistrySource -PathType Leaf)) {
    throw "commit archive is missing bridge identity registry: $identityRegistrySource"
}

. (Join-Path $materializedRebootRoot 'BridgeCodeContext.ps1')
$hostStage = $null
$hostConfigSha256 = ''
if ($HostConfigPath -cne '') {
    . (Join-Path $materializedRebootRoot 'WdHostPaths.ps1')
    $hostStageInputs = @{
        Root = $materializedRebootRoot
        HostConfigPath = $HostConfigPath
        MachineRoot = $machineFull
        BundleStore = $storeFull
        HostTrust = $hostTrust
    }
    $hostStage = Initialize-WdHostBundleStage @hostStageInputs
    $hostConfigSha256 = $hostStage.ConfigSha256
}
$sourceHashes = Get-RelativeFileHashMap -Root $materializedRebootRoot
$sourcePaths = @{}
foreach ($name in $sourceHashes.Keys) {
    $sourcePaths[[string]$name] = Join-Path $materializedRebootRoot ([string]$name)
}
foreach ($file in @(
        Get-ChildItem -LiteralPath $toolsBootstrapSource -File |
            Sort-Object Name
    )) {
    $relativeName = 'tools-bootstrap/.agent-bridge/bin/{0}' -f $file.Name
    $sourceHashes[$relativeName] = (
        Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256
    ).Hash.ToUpperInvariant()
    $sourcePaths[$relativeName] = $file.FullName
}
$checkedResultSource = Join-Path $archiveRoot 'tools/CheckedPowerShellResult.ps1'
$checkedResultRelative = 'tools-bootstrap/.agent-bridge/bin/CheckedPowerShellResult.ps1'
$sourceHashes[$checkedResultRelative] = (Get-FileHash -LiteralPath $checkedResultSource -Algorithm SHA256).Hash.ToUpperInvariant()
$sourcePaths[$checkedResultRelative] = $checkedResultSource
$sourceHashes['CheckedPowerShellResult.ps1'] = $sourceHashes[$checkedResultRelative]
$sourcePaths['CheckedPowerShellResult.ps1'] = $checkedResultSource
foreach ($relative in $wakeLibraryFiles.Keys) {
    $source = Join-Path $archiveRoot $relative
    $bundlePath = $wakeLibraryFiles[$relative]
    $sourceHashes[$bundlePath] = (Get-FileHash -LiteralPath $source -Algorithm SHA256 -ErrorAction Stop).Hash.ToUpperInvariant()
    $sourcePaths[$bundlePath] = $source
}
$identityRegistryRelative = 'tools-bootstrap/configs/bridge_identity_registry.json'
$sourceHashes[$identityRegistryRelative] = (
    Get-FileHash -LiteralPath $identityRegistrySource -Algorithm SHA256
).Hash.ToUpperInvariant()
$sourcePaths[$identityRegistryRelative] = $identityRegistrySource

# Pinned bridge communication-code package: exact-commit Python files plus
# the hash-pinned wheel closure and its extracted site, all manifest-hashed.
$bridgeCodePackage = Get-WdBridgeCodePackageDefinition `
    -Path (Join-Path $materializedRebootRoot 'bridge-code-files.json')
$bridgeCodeDefinition = $bridgeCodePackage.Definition
foreach ($relativeCodeFile in @($bridgeCodeDefinition.python_files | ForEach-Object { [string]$_ })) {
    $codeSource = Join-Path $archiveRoot ($relativeCodeFile.Replace('/', '\'))
    if (-not (Test-Path -LiteralPath $codeSource -PathType Leaf)) {
        throw "commit archive is missing pinned bridge code file: $relativeCodeFile"
    }
    $relativeName = 'tools-bootstrap/' + $relativeCodeFile
    $sourceHashes[$relativeName] = (
        Get-FileHash -LiteralPath $codeSource -Algorithm SHA256
    ).Hash.ToUpperInvariant()
    $sourcePaths[$relativeName] = $codeSource
}
$materializedFleet = Get-Content -LiteralPath (
    Join-Path $materializedRebootRoot 'wd-fleet.json'
) -Raw | ConvertFrom-Json -ErrorAction Stop
$rcoEnrollment = $null
if ($null -ne $rcoEnrollmentText) {
    . (Join-Path $toolsBootstrapSource 'BridgeLogReader.ps1')
    $rcoEnrollment = ConvertFrom-WdRcoEnrollmentRecord -Text $rcoEnrollmentText -SourceCommit $head
}
$mindRuntimeDescriptors = $null
if ($MindRuntimeDescriptorSetPath -cne '') {
    . (Join-Path $toolsBootstrapSource 'BridgeLogReader.ps1')
    $workerName = 'tools-bootstrap/tools/wd_mind_e5_worker.py'
    if (-not $sourceHashes.Contains($workerName)) { throw 'Mind runtime worker is absent from exact source package' }
    $withMindWorkers = $false
    if ($sourceHashes.Contains('wd-worker-lanes.json')) {
        $rosterHelper = Read-Utf8DeploymentSnapshot -Path $sourcePaths['Invoke-WdMindStartupRead.ps1']
        if ($rosterHelper.Hash -cne $sourceHashes['Invoke-WdMindStartupRead.ps1']) {
            throw 'Mind startup helper differs from archived source'
        }
        . ([scriptblock]::Create($rosterHelper.Text))
        $workerSnapshot = Read-Utf8DeploymentSnapshot -Path $sourcePaths['wd-worker-lanes.json']
        if ($workerSnapshot.Hash -cne $sourceHashes['wd-worker-lanes.json'] -or
            -not [WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator]::IsValid([string]$workerSnapshot.Text)) {
            throw 'Mind worker configuration differs from archived source'
        }
        $workerConfig = ConvertFrom-Json -InputObject $workerSnapshot.Text -ErrorAction Stop
        $mindWorkers = @(Get-WdMindEnrolledWorkerNames -Config $workerConfig -Fleet $materializedFleet)
        $withMindWorkers = $mindWorkers.Count -gt 0
    }
    $mindRuntimeDescriptors = Read-WdMindRuntimeDescriptorSet -Path $MindRuntimeDescriptorSetPath `
        -SourceCommit $head -WorkerSha256 ([string]$sourceHashes[$workerName]).ToLowerInvariant() -WithMindWorkers:$withMindWorkers
    if ($mindRuntimeDescriptors.Files.Contains('wd-mind-history-prefix.json')) {
        $readerName = 'tools-bootstrap/tools/wd_mind_history_prefix_readonly.py'
        if (-not $sourceHashes.Contains($readerName) -or
            $sourceHashes[$readerName] -ine '8e0aadbcaa73584cc171adbd488140f6e950fda40561eb7048ac18637820a68d') {
            throw 'Mind history reader differs from exact source package'
        }
    }
    Assert-WdMindRuntimeHistoryModules -Set $mindRuntimeDescriptors -SourceHashes $sourceHashes
}
$mindPolicyApproval = New-WdMindPolicyApprovalDescriptor -PolicyPath $MindIdentifierPolicyPath `
    -ApprovalReferenceSha256 $MindApprovalReferenceSha256
if ($null -ne $mindPolicyApproval -and ($null -eq $mindRuntimeDescriptors -or
    -not $mindRuntimeDescriptors.Files.Contains('wd-mind-runtime-location.json') -or
    -not $mindRuntimeDescriptors.Files.Contains('wd-mind-message-policy.json'))) {
    throw 'Mind policy approval requires the complete source-bound runtime descriptor set'
}
Assert-WdMindRuntimeOwnerGrantPolicy -Set $mindRuntimeDescriptors -Approval $mindPolicyApproval
$manualFleetAgents = @()
$manualActivation = $null
if ($null -ne $manualApprovalText) {
    $manualFleetAgents = @($materializedFleet.lanes | ForEach-Object { [string]$_.agent }) + @([string]$materializedFleet.tools_supervisor.agent)
    . (Join-Path $toolsBootstrapSource 'BridgeLogReader.ps1')
    $manualActivation = ConvertFrom-WdManualExecutionApprovalRecord -Text $manualApprovalText `
        -SourceCommit $head -DefinitionHash $bridgeCodePackage.Hash -Definition $bridgeCodeDefinition -FleetAgentNames $manualFleetAgents
}
$bridgePythonProperty = $materializedFleet.PSObject.Properties['bridge_python']
if (
    $null -eq $bridgePythonProperty -or
    [string]::IsNullOrWhiteSpace([string]$bridgePythonProperty.Value.executable)
) {
    throw 'fleet manifest is missing bridge_python.executable'
}
if ($null -eq $hostStage) {
    $bridgePython = Resolve-WdBridgePythonExecutable -ConfiguredPath ([string]$bridgePythonProperty.Value.executable)
    $bridgeBuildPython = $bridgePython
} else {
    $bridgePython = $hostStage.RuntimePython
    $bridgeBuildPython = $hostStage.BuildPython
}
$bridgeWheelStaging = Join-Path $materializationRoot ([string]$bridgeCodeDefinition.wheel_store_relative)
$bridgeSiteStaging = Join-Path $materializationRoot ([string]$bridgeCodeDefinition.python_site_relative)
Write-Host 'Staging the hash-pinned bridge Python dependency closure...'
$pythonPin = $null
if ($null -ne $hostTrust) {
    $pythonPin = Open-WdHostStageExecutable -Path $bridgeBuildPython.Path -ExpectedSha256 $hostTrust.PythonSha256
}
try {
    $bridgePythonStage = Install-WdBridgePythonSite `
        -Definition $bridgeCodeDefinition `
        -PythonExecutable $bridgeBuildPython.Path `
        -WheelDirectory $bridgeWheelStaging `
        -SiteDirectory $bridgeSiteStaging `
        -WorkDirectory (Join-Path $materializationRoot 'python-work') `
        -WheelSource $WheelSource
}
finally {
    if ($null -ne $pythonPin) { $pythonPin.Dispose() }
}
Add-WdMindRuntimeDescriptorFiles -Set $mindRuntimeDescriptors -SourceHashes $sourceHashes -SourcePaths $sourcePaths `
    -StagingRoot (Join-Path $materializationRoot 'mind-runtime-descriptors')
Add-WdMindPolicyApprovalDescriptor -Approval $mindPolicyApproval -SourceHashes $sourceHashes -SourcePaths $sourcePaths `
    -StagingRoot (Join-Path $materializationRoot 'mind-runtime-descriptors')
foreach ($stagedName in @($bridgePythonStage.Wheels.Keys)) {
    $sourceHashes['tools-bootstrap/' + $stagedName] = [string]$bridgePythonStage.Wheels[$stagedName]
    $sourcePaths['tools-bootstrap/' + $stagedName] = Join-Path $materializationRoot (
        ([string]$stagedName).Replace('/', '\')
    )
}
foreach ($stagedName in @($bridgePythonStage.Site.Keys)) {
    $sourceHashes['tools-bootstrap/' + $stagedName] = [string]$bridgePythonStage.Site[$stagedName]
    $sourcePaths['tools-bootstrap/' + $stagedName] = Join-Path $materializationRoot (
        ([string]$stagedName).Replace('/', '\')
    )
}
foreach ($required in @(
        'start-wd-all.ps1',
        'start-wd-agent.ps1',
        'Get-WdMindReadConfig.ps1',
        'Invoke-WdMindStartupRead.ps1',
        'Send-WdContinuityAlert.ps1',
        'Invoke-WdLaneTurnLoop.ps1',
        'Invoke-WdCodexConversationLoop.ps1',
        'Show-WdOperatorConversation.ps1',
        'Get-WdSwarmParallelStatus.ps1',
        'Write-WdLaneCurrentState.ps1',
        'Watch-CodexPrompts.ps1',
        'start-wd-tools-consumer.ps1',
        'Get-WdNativeWakePrompt.ps1',
        'Resolve-WdNativeWakeRejection.ps1',
        'WAKE_PROCEDURE_LEAD.md',
        'WAKE_PROCEDURE_TOOLS.md',
        'Invoke-WdToolsCodex.ps1',
        'wd-fleet.json',
        'wd-claude-event-driven-settings.json',
        'wd_supervisor.ps1',
        'wd_supervisor_loop.json',
        'WdBridgeLimitedBootstrap.ps1',
        'WdSupervisedWatcherReservations.ps1',
        'WdWakePublisherLifecycle.ps1',
        'WdWakeRestoreChannel.ps1',
        'WdWakePublisherRetirement.ps1',
        'WdWorkerLanes.ps1',
        'WdWakeFleetRoster.ps1',
        'start-wd-worker-lane.ps1',
        'start-wd-mind-owner.ps1',
        'start-wd-quota-cockpit.ps1',
        'wd-worker-lanes.json',
        'wd-worker-role-grok-build-1.md',
        'wd-worker-role-gemini-build-1.md',
        'Resolve-WdGrokModel.ps1',
        'Register-WdScheduledTasks.ps1',
        'Set-WdTaskConsoleContainment.ps1',
        'BOOT_AFTER_REBOOT.md',
        'BridgeCodeContext.ps1',
        'Invoke-WdBridgePython.ps1',
        'bridge-code-files.json',
        'WD_LOCAL_GPU_GUIDE.md',
        'WD_SWARM_PARALLEL_POLICY_V1.md',
        'WD_SWARM_TARGET_STATE_V1.md',
        'WaggleDanceSwarmAi.png',
        'tools-bootstrap/.agent-bridge/bin/AgentBridgeSessionIdentity.ps1',
            'tools-bootstrap/.agent-bridge/bin/ClaimLeaseHeartbeat.ps1',
            'tools-bootstrap/.agent-bridge/bin/BridgeNamedMutex.ps1',
            'tools-bootstrap/.agent-bridge/bin/BridgeV2QueueMutex.ps1',
        'tools-bootstrap/.agent-bridge/bin/BridgeIncrementalReader.ps1',
        'tools-bootstrap/.agent-bridge/bin/BridgeLogReader.ps1',
        'tools-bootstrap/.agent-bridge/bin/Drain-AcceptedBridgeQueue.ps1',
        'tools-bootstrap/.agent-bridge/bin/Restore-BridgeSpool.ps1',
        'tools-bootstrap/.agent-bridge/bin/Send-Liveness.ps1',
        'tools-bootstrap/.agent-bridge/bin/Start-AgentBridgeConsumerLoop.ps1',
        'tools-bootstrap/.agent-bridge/bin/Start-AgentBridgeSession.ps1',
        'tools-bootstrap/.agent-bridge/bin/Start-BridgeHeartbeat.ps1',
        'tools-bootstrap/.agent-bridge/bin/Test-BridgeWake.ps1',
        'tools-bootstrap/.agent-bridge/bin/Watch-Bridge.ps1',
        'tools-bootstrap/.agent-bridge/bin/Write-AgentEvent.ps1',
        'tools-bootstrap/configs/bridge_identity_registry.json'
    )) {
    if (-not $sourceHashes.Contains($required)) {
        throw "required reboot bundle file is missing: $required"
    }
}

$targetRoot = Assert-ChildPath -Parent $storeFull -Child (Join-Path $storeFull $head)
$manifestObject = [ordered]@{
    schema_version = 1
    source_commit = $head
    source_branch = $branch
    source_upstream = $upstream
    installed_at_utc = [DateTime]::UtcNow.ToString('o')
    bridge_code_package = [ordered]@{
        schema = [string]$bridgeCodeDefinition.schema
        definition_sha256 = $bridgeCodePackage.Hash
        python_executable = $bridgePython.Path
        python_executable_sha256 = $bridgePython.Sha256
        wheel_count = @($bridgePythonStage.Wheels.Keys).Count
        site_file_count = @($bridgePythonStage.Site.Keys).Count
        isolation_scope = 'per_tool_call_only'
    }
    files = $sourceHashes
}
if ($null -ne $manualActivation) {
    $manifestObject['manual_execution'] = $manualActivation
}
Add-WdRcoEnrollmentToManifest -Manifest $manifestObject -Enrollment $rcoEnrollment
if ($hostConfigSha256 -cne '') {
    $manifestObject['host_config_sha256'] = $hostConfigSha256
}
if ($hostTrustSha256 -cne '') {
    $manifestObject['host_trust_sha256'] = $hostTrustSha256
}

Write-Host "WD reboot bundle source: $branch@$head"
Write-Host "Install target: $targetRoot"

Write-Host 'Running mutation-free deployment preflight...'
if ($StageOnly) {
    Write-Host '  stage-only: Grok resolution and task registration preflight skipped by the installer itself'
}
# Supervisor OFF is a standing install precondition, independent of -SkipTaskRegistration: the
# installer never disables WD-Supervisor itself, and Register-WdScheduledTasks -Apply only
# preserves whatever enabled state it finds. A missing task is admitted only together with
# -SkipTaskRegistration (nothing to re-point, nothing that can start); it is reported, never silent.
# Read-only. The actual install repeats it right before the first machine write and right before
# Register-WdScheduledTasks -Apply (-Recheck): each recheck narrows the window after the preflight, it is
# not an atomic lock against a task enabled from outside in between. Task names match case-insensitively,
# as the scheduler and Register-WdScheduledTasks -TaskName look them up.
function Assert-WdSupervisorTaskOff {
    param([switch] $Recheck)
    $supervisorTasks = @(Get-ScheduledTask | Where-Object { [string]$_.TaskName -eq 'WD-Supervisor' })
    if ($supervisorTasks.Count -gt 1) {
        throw 'refusing to deploy: more than one WD-Supervisor scheduled task exists'
    }
    if ($supervisorTasks.Count -eq 0) {
        if (-not $SkipTaskRegistration) {
            throw 'refusing to deploy: the WD-Supervisor scheduled task is missing; pass -SkipTaskRegistration to deploy without it'
        }
        if (-not $Recheck) {
            Write-Warning 'WD-Supervisor scheduled task is missing; -SkipTaskRegistration given, so no task is registered or changed.'
        }
        return
    }
    if ([bool]$supervisorTasks[0].Settings.Enabled -or [string]$supervisorTasks[0].State -ceq 'Running') {
        throw (
            'refusing to deploy: WD-Supervisor must be Disabled and not Running (enabled={0}, state={1}); ' +
            'this installer never disables it itself'
        ) -f [bool]$supervisorTasks[0].Settings.Enabled, [string]$supervisorTasks[0].State
    }
}
if (-not $StageOnly) {
    Assert-WdSupervisorTaskOff
    # The same read-only (no -Apply) Grok recovery readiness the actual install asserts before any write.
    $grokRecoveryReadiness = Join-Path $materializedRebootRoot 'Initialize-WdGrokRecovery.ps1'
    & $grokRecoveryReadiness | Out-Host
}
if ($DryRun -and -not $SkipGrokResolve) {
    Write-Host '  dry-run: the live Grok model probe is skipped; a dry run never contacts the provider'
}
if (-not $SkipGrokResolve -and -not $StageOnly -and -not $DryRun) {
    & (Join-Path $materializedRebootRoot 'Resolve-WdGrokModel.ps1') `
        -DryRun `
        -OutputDirectory $machineFull |
        Out-Host
}
if (-not $SkipTaskRegistration -and -not $StageOnly) {
    & (Join-Path $materializedRebootRoot 'Register-WdScheduledTasks.ps1') `
        -SupervisorScript (Join-Path $materializedRebootRoot 'wd_supervisor.ps1') `
        -SupervisorWorkingDirectory $machineFull
}

if ($DryRun) {
    Write-Host 'DRY RUN: no files, tasks, caches, or processes will be changed.'
    foreach ($name in $sourceHashes.Keys) {
        Write-Host ("  {0}  {1}" -f $sourceHashes[$name], $name)
    }
    return
}

Assert-WdMindRuntimeDescriptorInputs $mindRuntimeDescriptors
Assert-WdMindPolicyApprovalInput $mindPolicyApproval
if (-not (Test-Path -LiteralPath $storeFull -PathType Container)) {
    [void](New-Item -ItemType Directory -Path $storeFull -Force)
}
[void](Assert-WdPathWithoutReparse `
    -Path $storeFull `
    -TrustedRoot $persistentDriveRoot `
    -ExpectedType Directory)
if (Test-Path -LiteralPath $targetRoot) {
    [void](Assert-WdPathWithoutReparse `
        -Path $targetRoot `
        -TrustedRoot $storeFull `
        -ExpectedType Directory)
    $existingManifest = Join-Path $targetRoot 'deployment-manifest.json'
    if (-not (Test-Path -LiteralPath $existingManifest -PathType Leaf)) {
        throw "existing commit directory is incomplete: $targetRoot"
    }
} else {
    $stage = Assert-ChildPath -Parent $storeFull -Child (
        Join-Path $storeFull ('.stage-' + [guid]::NewGuid().ToString('N'))
    )
    [void](New-Item -ItemType Directory -Path $stage)
    [void](Assert-WdPathWithoutReparse `
        -Path $stage `
        -TrustedRoot $storeFull `
        -ExpectedType Directory)
    try {
        foreach ($name in $sourceHashes.Keys) {
            $destination = Join-Path $stage $name
            $destinationParent = Split-Path -Parent $destination
            if (-not (Test-Path -LiteralPath $destinationParent -PathType Container)) {
                [void](New-Item -ItemType Directory -Path $destinationParent -Force)
            }
            Copy-Item -LiteralPath $sourcePaths[[string]$name] -Destination $destination
            [void](Assert-WdPathWithoutReparse `
                -Path $destination `
                -TrustedRoot $stage `
                -ExpectedType Leaf)
            $copiedHash = (
                Get-FileHash -LiteralPath $destination -Algorithm SHA256
            ).Hash.ToUpperInvariant()
            if ($copiedHash -cne $sourceHashes[$name]) {
                throw "copied reboot bundle hash mismatch: $name"
            }
        }
        Write-Utf8NoBomAtomic `
            -Path (Join-Path $stage 'deployment-manifest.json') `
            -Content (($manifestObject | ConvertTo-Json -Depth 8) + [Environment]::NewLine)
        Move-Item -LiteralPath $stage -Destination $targetRoot
        [void](Assert-WdPathWithoutReparse `
            -Path $targetRoot `
            -TrustedRoot $storeFull `
            -ExpectedType Directory)
    } catch {
        if (Test-Path -LiteralPath $stage) {
            Remove-Item -LiteralPath $stage -Recurse -Force
        }
        throw
    }
}

$installedManifestPath = Join-Path $targetRoot 'deployment-manifest.json'
[void](Assert-WdPathWithoutReparse `
    -Path $installedManifestPath `
    -TrustedRoot $targetRoot `
    -ExpectedType Leaf)
$installedManifestSnapshot = Read-Utf8DeploymentSnapshot `
    -Path $installedManifestPath
if (($null -ne $manualActivation -or $null -ne $rcoEnrollment -or $null -ne $mindRuntimeDescriptors -or $null -ne $mindPolicyApproval) -and
    -not [WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator]::IsValid([string]$installedManifestSnapshot.Text)) {
    throw 'installed manual execution manifest violates the strict JSON contract'
}
$installedJsonArguments = @{ InputObject = [string]$installedManifestSnapshot.Text; ErrorAction = 'Stop' }
if ($null -ne $rcoEnrollment -and (Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) {
    $installedJsonArguments['DateKind'] = 'String'
}
$installedManifest = ConvertFrom-Json @installedJsonArguments
$installedManifestHash = ([string]$installedManifestSnapshot.Hash).ToUpperInvariant()
if (
    [int]$installedManifest.schema_version -ne 1 -or
    [string]$installedManifest.source_commit -cne $head
) {
    throw "installed reboot bundle manifest does not match commit $head"
}
Assert-WdManualExecutionManifestBinding -Deployment $installedManifest -ExpectedActivation $manualActivation `
    -SourceCommit $head -DefinitionHash $bridgeCodePackage.Hash -Definition $bridgeCodeDefinition -FleetAgentNames $manualFleetAgents
Assert-WdRcoEnrollmentManifestBinding -Deployment $installedManifest -ExpectedEnrollment $rcoEnrollment -SourceCommit $head
Assert-WdHostConfigManifestBinding -Manifest $installedManifest -ConfigSha256 $hostConfigSha256 -TrustSha256 $hostTrustSha256
$installedHashProperties = @($installedManifest.files.PSObject.Properties)
if ($installedHashProperties.Count -ne $sourceHashes.Count) {
    throw "installed reboot bundle file set does not match commit $head"
}
foreach ($name in $sourceHashes.Keys) {
    $installedProperty = $installedManifest.files.PSObject.Properties[$name]
    if (
        $null -eq $installedProperty -or
        [string]$installedProperty.Value -cne [string]$sourceHashes[$name]
    ) {
        throw "installed reboot bundle manifest hash differs from source commit: $name"
    }
}
foreach ($property in $installedManifest.files.PSObject.Properties) {
    $installedFile = Join-Path $targetRoot $property.Name
    [void](Assert-WdPathWithoutReparse `
        -Path $installedFile `
        -TrustedRoot $targetRoot `
        -ExpectedType Leaf)
    $actual = (Get-FileHash -LiteralPath $installedFile -Algorithm SHA256).Hash
    if ($actual -cne [string]$property.Value) {
        throw "installed reboot bundle integrity mismatch: $($property.Name)"
    }
}
$expectedInstalledSet = @{ 'deployment-manifest.json' = $true }
foreach ($property in $installedManifest.files.PSObject.Properties) {
    $expectedInstalledSet[
        ([string]$property.Name).Replace('\', '/').ToLowerInvariant()
    ] = $true
}
$targetPrefix = (Resolve-FullPath $targetRoot).TrimEnd('\') + '\'
$actualInstalledFiles = @(
    Get-ChildItem -LiteralPath $targetRoot -Recurse -File -ErrorAction Stop
)
if ($actualInstalledFiles.Count -ne $expectedInstalledSet.Count) {
    throw "installed reboot bundle contains an unexpected recursive file set"
}
foreach ($file in $actualInstalledFiles) {
    $fullName = Resolve-FullPath $file.FullName
    if (-not $fullName.StartsWith(
            $targetPrefix,
            [StringComparison]::OrdinalIgnoreCase
        )) {
        throw "installed reboot bundle enumeration escaped target root: $fullName"
    }
    $relativeName = $fullName.Substring($targetPrefix.Length).Replace('\', '/')
    if (-not $expectedInstalledSet.ContainsKey($relativeName.ToLowerInvariant())) {
        throw "installed reboot bundle contains unexpected file: $relativeName"
    }
}

if ($StageOnly) {
    Write-Host ''
    Write-Host 'STAGE ONLY: commit-addressed bundle verified and left staged.' -ForegroundColor Green
    Write-Host ('  staged bundle:              {0}' -f $targetRoot)
    Write-Host ('  deployment manifest sha256: {0}' -f $installedManifestHash)
    Write-Host ('  final pair to pin (an operator input, not a signature): -ExpectedFinalCommit {0} -ExpectedFinalManifestHash {1}' -f $head, $installedManifestHash)
    Write-Host '  untouched: machine wrappers, data copies, reboot state pointers, integrity files, Grok resolution, scheduled tasks, live supervisor, watchers and sessions.'
    if ($null -eq $hostStage) {
        Write-Host '  activation is a separate cold switch: run this installer without -StageOnly only after the supervisor task is disabled and its invocation has exited.'
    } else {
        Write-Host '  host configuration preview: activation requires the portable launcher integration.'
    }
    return
}

# The actual install binds to the exact operator-pinned pair BEFORE the migration or any machine wrapper,
# data file or pointer changes. A mismatch leaves the verified bundle staged and changes nothing else. The
# pair is recorded operator input only: it is not a signature and is not cryptographic authentication.
if (
    $ExpectedFinalCommit -cnotmatch '^[0-9a-f]{40}$' -or
    $ExpectedFinalManifestHash -cnotmatch '^[0-9A-F]{64}$' -or
    $ExpectedFinalCommit -cne $head -or
    $ExpectedFinalManifestHash -cne $installedManifestHash
) {
    throw ((
        'refusing to activate: the operator-pinned final pair (commit {0}, manifest sha256 {1}) does not ' +
        'match this install (commit {2}, manifest sha256 {3}); nothing on the machine was changed'
    ) -f $ExpectedFinalCommit, $ExpectedFinalManifestHash, $head, $installedManifestHash)
}
# Migration is explicit and must finish before changing the fleet's pointers.
& (Join-Path $targetRoot 'Initialize-WdGrokRecovery.ps1') | Out-Host
$wrapperSpecs = @(
    [pscustomobject]@{ Name = 'CheckedPowerShellResult.ps1'; Target = 'CheckedPowerShellResult.ps1'; Kind = 'library'; Agent = '' },
    [pscustomobject]@{ Name = 'Invoke-WdGrok.ps1'; Target = 'Invoke-WdGrok.ps1'; Kind = 'grok'; Agent = '' },
    [pscustomobject]@{ Name = 'start-wd-all.ps1'; Target = 'start-wd-all.ps1'; Kind = 'fleet'; Agent = '' },
    [pscustomobject]@{ Name = 'start-wd-agent.ps1'; Target = 'start-wd-agent.ps1'; Kind = 'agent'; Agent = '' },
    [pscustomobject]@{ Name = 'start-wd-codex-lead.ps1'; Target = 'start-wd-agent.ps1'; Kind = 'agent'; Agent = 'codex-lead-1' },
    [pscustomobject]@{ Name = 'start-wd-codex-tools.ps1'; Target = 'start-wd-tools-consumer.ps1'; Kind = 'tools'; Agent = '' },
    [pscustomobject]@{ Name = 'start-wd-claude-rco.ps1'; Target = 'start-wd-agent.ps1'; Kind = 'agent'; Agent = 'claude-rco-1' },
    [pscustomobject]@{ Name = 'start-wd-claude-rco2.ps1'; Target = 'start-wd-agent.ps1'; Kind = 'agent'; Agent = 'claude-rco-2' },
    [pscustomobject]@{ Name = 'start-wd-fable-5.ps1'; Target = 'start-wd-agent.ps1'; Kind = 'agent'; Agent = 'fable-5' },
    [pscustomobject]@{ Name = 'wd_supervisor.ps1'; Target = 'wd_supervisor.ps1'; Kind = 'supervisor'; Agent = '' },
    [pscustomobject]@{ Name = 'start-wd-tools-consumer.ps1'; Target = 'start-wd-tools-consumer.ps1'; Kind = 'tools'; Agent = '' }
)
$dataSpecs = @(
    [pscustomobject]@{ Name = 'wd_supervisor_loop.json'; Target = 'wd_supervisor_loop.json' },
    # Replace the legacy opaque-command snapshot too, so no machine-local
    # reboot artifact retains a dead, versioned WindowsApps executable.
    [pscustomobject]@{ Name = 'wd_supervisor_loop_snapshot.json'; Target = 'wd_supervisor_loop.json' },
    [pscustomobject]@{ Name = 'BOOT_AFTER_REBOOT.md'; Target = 'BOOT_AFTER_REBOOT.md' },
    [pscustomobject]@{ Name = 'Set-WdTaskConsoleContainment.ps1'; Target = 'Set-WdTaskConsoleContainment.ps1' },
    [pscustomobject]@{ Name = 'WD_LOCAL_GPU_GUIDE.md'; Target = 'WD_LOCAL_GPU_GUIDE.md' },
    [pscustomobject]@{ Name = 'WD_SWARM_PARALLEL_POLICY_V1.md'; Target = 'WD_SWARM_PARALLEL_POLICY_V1.md' },
    [pscustomobject]@{ Name = 'Write-WdLaneCurrentState.ps1'; Target = 'Write-WdLaneCurrentState.ps1' },
    [pscustomobject]@{ Name = 'Get-WdSwarmParallelStatus.ps1'; Target = 'Get-WdSwarmParallelStatus.ps1' }
)

# Supervisor OFF again right before the first machine write: it may have been enabled since the preflight.
Assert-WdSupervisorTaskOff -Recheck
if (-not (Test-Path -LiteralPath $machineFull -PathType Container)) {
    [void](New-Item -ItemType Directory -Path $machineFull -Force)
}
[void](Assert-WdPathWithoutReparse `
    -Path $machineFull `
    -TrustedRoot $persistentDriveRoot `
    -ExpectedType Directory)

$backupRoot = Join-Path $machineFull (
    'wd-reboot-backups\{0}-{1}-{2}' -f
        [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ'),
        $PID,
        [guid]::NewGuid().ToString('N').Substring(0, 8)
)
$transactionNames = @(
    @($wrapperSpecs | ForEach-Object { [string]$_.Name })
    @($dataSpecs | ForEach-Object { [string]$_.Name })
    @(
        'WD_REBOOT_STATE_CURRENT.json',
        'WD_REBOOT_STATE_CURRENT.md',
        'WD_REBOOT_INTEGRITY_CURRENT.sha256',
        'WD_REBOOT_INTEGRITY_CURRENT.json',
        'WD_GROK_MODEL_CURRENT.json',
        'WD_GROK_MODEL_CURRENT.md'
    )
) | Select-Object -Unique
$backedUp = $false
$originallyPresent = @{}
foreach ($name in $transactionNames) {
    $machinePath = Assert-ChildPath -Parent $machineFull -Child (
        Join-Path $machineFull $name
    )
    $present = Test-Path -LiteralPath $machinePath -PathType Leaf
    $originallyPresent[$name] = $present
    if ($present) {
        if (-not $backedUp) {
            [void](New-Item -ItemType Directory -Path $backupRoot -Force)
            $backedUp = $true
        }
        Copy-Item -LiteralPath $machinePath -Destination (Join-Path $backupRoot $name)
    }
}

$machineMutationStarted = $false
try {
$machineMutationStarted = $true
foreach ($spec in $wrapperSpecs) {
    $machinePath = Join-Path $machineFull $spec.Name
    $target = Join-Path $targetRoot $spec.Target
    $hash = [string]$installedManifest.files.($spec.Target)
    $wrapper = New-ForwardingWrapper `
        -Target $target `
        -ExpectedHash $hash `
        -ExpectedManifestHash $installedManifestHash `
        -WrapperKind $spec.Kind `
        -FixedAgent $spec.Agent `
        -ExpectedFinalCommit $ExpectedFinalCommit `
        -ExpectedFinalManifestHash $ExpectedFinalManifestHash
    Write-Utf8NoBomAtomic -Path $machinePath -Content $wrapper
}

foreach ($spec in $dataSpecs) {
    $machinePath = Join-Path $machineFull $spec.Name
    $content = Get-Content -LiteralPath (Join-Path $targetRoot $spec.Target) -Raw
    Write-Utf8NoBomAtomic -Path $machinePath -Content $content
}

$state = [ordered]@{
    schema_version = 1
    source_commit = $head
    source_branch = $branch
    active_bundle = $targetRoot
    fleet_manifest = (Join-Path $targetRoot 'wd-fleet.json')
    manifest_sha256 = $installedManifestHash
    final_commit = $ExpectedFinalCommit
    final_manifest_sha256 = $ExpectedFinalManifestHash
    final_pair_note = 'operator-pinned pair recorded by the installer; not a signature or cryptographic authentication'
    installed_at_utc = [DateTime]::UtcNow.ToString('o')
    precedence = @(
        'live bridge state',
        'valid compact per-lane checkpoint',
        'WD_REBOOT_STATE_CURRENT',
        'newer per-agent and fleet Markdown handoffs as fallback',
        'dated historical reboot snapshots'
    )
}
Write-Utf8NoBomAtomic `
    -Path (Join-Path $machineFull 'WD_REBOOT_STATE_CURRENT.json') `
    -Content (($state | ConvertTo-Json -Depth 6) + [Environment]::NewLine)
$stateMarkdown = @"
# WaggleDance reboot state — current pointer

Generated from pushed Git commit ``$head`` on branch ``$branch``.

Active bundle: ``$targetRoot``

Precedence after restart:

1. Live bridge state read without acknowledging stale events.
2. A valid compact per-lane checkpoint.
3. This current bundle pointer, fleet roles, lane prompt, and parallel policy.
4. Newer fleet and per-agent Markdown handoffs as fallback.
5. Dated reboot snapshots as historical evidence only.

The reboot path grants no merge, deploy, signature, canary, runtime-authority,
or ``claim_safe`` permission.  The merge-driver StandingOneShot remains in
deliberate HOLD.
"@
Write-Utf8NoBomAtomic `
    -Path (Join-Path $machineFull 'WD_REBOOT_STATE_CURRENT.md') `
    -Content ($stateMarkdown + [Environment]::NewLine)

$integrityLines = New-Object System.Collections.Generic.List[string]
foreach ($spec in $wrapperSpecs) {
    $machinePath = Join-Path $machineFull $spec.Name
    $integrityLines.Add((
        '{0} *{1}' -f (
            Get-FileHash -LiteralPath $machinePath -Algorithm SHA256
        ).Hash.ToUpperInvariant(),
        $machinePath
    ))
}
foreach ($spec in $dataSpecs) {
    $machinePath = Join-Path $machineFull $spec.Name
    $integrityLines.Add((
        '{0} *{1}' -f (
            Get-FileHash -LiteralPath $machinePath -Algorithm SHA256
        ).Hash.ToUpperInvariant(),
        $machinePath
    ))
}
foreach ($property in $installedManifest.files.PSObject.Properties) {
    $integrityLines.Add((
        '{0} *{1}' -f [string]$property.Value, (Join-Path $targetRoot $property.Name)
    ))
}
Write-Utf8NoBomAtomic `
    -Path (Join-Path $machineFull 'WD_REBOOT_INTEGRITY_CURRENT.sha256') `
    -Content (($integrityLines -join [Environment]::NewLine) + [Environment]::NewLine)
Write-Utf8NoBomAtomic `
    -Path (Join-Path $machineFull 'WD_REBOOT_INTEGRITY_CURRENT.json') `
    -Content (Get-Content -LiteralPath $installedManifestPath -Raw)

if (-not $SkipGrokResolve) {
    & (Join-Path $targetRoot 'Resolve-WdGrokModel.ps1') -OutputDirectory $machineFull | Out-Host
}
if (-not $SkipTaskRegistration) {
    # And right before re-pointing the task; a refusal here rolls the machine files back.
    Assert-WdSupervisorTaskOff -Recheck
    & (Join-Path $targetRoot 'Register-WdScheduledTasks.ps1') `
        -Apply `
        -SupervisorScript (Join-Path $machineFull 'wd_supervisor.ps1') `
        -SupervisorWorkingDirectory $machineFull
}
}
catch {
    $deploymentFailure = $_
    $rollbackErrors = New-Object System.Collections.Generic.List[string]
    if ($machineMutationStarted) {
        foreach ($name in $transactionNames) {
            $machinePath = Join-Path $machineFull $name
            try {
                if ([bool]$originallyPresent[$name]) {
                    Copy-Item `
                        -LiteralPath (Join-Path $backupRoot $name) `
                        -Destination $machinePath `
                        -Force
                }
                elseif (Test-Path -LiteralPath $machinePath -PathType Leaf) {
                    Remove-Item -LiteralPath $machinePath -Force
                }
            }
            catch {
                $rollbackErrors.Add("${name}: $($_.Exception.Message)")
            }
        }
    }
    if ($rollbackErrors.Count -gt 0) {
        throw (
            "deployment failed: {0}; rollback also failed: {1}" -f
                $deploymentFailure.Exception.Message,
                ($rollbackErrors -join '; ')
        )
    }
    throw $deploymentFailure
}

Write-Host ''
Write-Host 'WD reboot bundle installed and verified.' -ForegroundColor Green
Write-Host 'One-line restore:'
Write-Host (
    "  powershell -NoProfile -ExecutionPolicy Bypass -File '{0}' -Auto" -f
    (Join-Path $machineFull 'start-wd-all.ps1').Replace("'", "''")
)
if ($backedUp) {
    Write-Host "Previous machine-local launchers were backed up to: $backupRoot"
}
}
finally {
    if (Test-Path -LiteralPath $materializationRoot -PathType Container) {
        $verifiedTemporary = Assert-ChildPath `
            -Parent $temporaryParent `
            -Child $materializationRoot
        Remove-Item `
            -LiteralPath $verifiedTemporary `
            -Recurse `
            -Force `
            -ErrorAction SilentlyContinue
    }
}
