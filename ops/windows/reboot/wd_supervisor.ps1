#requires -Version 5.1
<#
.SYNOPSIS
    Fail-closed watchdog for bridge watchers, the Tools consumer, and drivers.

.DESCRIPTION
    In report-only mode, verifies the exact configured processes and deliberate
    merge-driver HOLD. With -Apply it starts only absent helpers and contains
    driver tasks that are running or enabled without proven non-Apply legacy
    arguments. It never enables a scheduled task and emits no synthetic bridge
    events.
    With -BridgeWorkersOnly (Supervisor OFF), containment is verify-only: it never disables,
    stops or otherwise changes a scheduled task, and an enabled, running, missing or unreadable
    merge-driver task refuses before any watcher or Tools reconciliation.
#>
[CmdletBinding()]
param(
    [switch] $Apply,
    [switch] $BridgeWorkersOnly,
    [string] $ConfigPath = '',
    [string] $LogPath = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if (-not $ConfigPath) {
    $ConfigPath = Join-Path $PSScriptRoot 'wd_supervisor_loop.json'
}
$selfPid = $PID
$actions = New-Object 'System.Collections.Generic.List[string]'

function Get-RequiredText {
    param(
        [Parameter(Mandatory)] [psobject] $Object,
        [Parameter(Mandatory)] [string] $Name
    )

    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property -or [string]::IsNullOrWhiteSpace([string]$property.Value)) {
        throw "supervisor configuration is missing '$Name'"
    }
    return [string]$property.Value
}

function Get-WdSupervisorToolsConversationPermissions {
    param([Parameter(Mandatory)] [psobject] $Tools)

    $property = $Tools.PSObject.Properties['conversation_permissions']
    if ($null -eq $property) {
        return @{
            NetworkAccess = $false
            AdditionalWritableRoots = @()
        }
    }
    $policy = $property.Value
    if (
        $null -eq $policy -or
        $policy -isnot [pscustomobject] -or
        @($policy.PSObject.Properties.Name | Where-Object {
                $_ -cnotin @('network_access', 'additional_writable_roots')
            }).Count -gt 0 -or
        $null -eq $policy.PSObject.Properties['network_access'] -or
        $policy.network_access -isnot [bool] -or
        $null -eq $policy.PSObject.Properties['additional_writable_roots'] -or
        $policy.additional_writable_roots -isnot [array]
    ) {
        throw (
            'Tools conversation permissions must explicitly contain a boolean ' +
            'network_access and array additional_writable_roots'
        )
    }
    foreach ($root in @($policy.additional_writable_roots)) {
        if ($root -isnot [string] -or [string]::IsNullOrWhiteSpace($root)) {
            throw 'Tools conversation writable roots must be nonempty strings'
        }
    }
    return @{
        NetworkAccess = [bool]$policy.network_access
        AdditionalWritableRoots = @($policy.additional_writable_roots)
    }
}

function Test-WdSupervisorJsonBooleanTrue {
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

function Test-WdSupervisorJsonIntegerRange {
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

function Read-Utf8SupervisorSnapshot {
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
    return [pscustomobject]@{
        Hash = $hash
        Text = $text
    }
}

function Initialize-SupervisorLogParent {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [switch] $Apply
    )

    # Apply preflights its durable log target before any process or task
    # reconciliation. Report-only mode must remain byte-inert.
    if (-not $Apply) { return }
    $fullPath = [IO.Path]::GetFullPath($Path)
    $parent = Split-Path -Parent $fullPath
    $missingParents = [Collections.Generic.List[string]]::new()
    $existingParent = $parent
    while (-not (Test-Path -LiteralPath $existingParent -PathType Container)) {
        $missingParents.Insert(0, $existingParent)
        $nextParent = Split-Path -Parent $existingParent
        if (
            [string]::IsNullOrWhiteSpace($nextParent) -or
            $nextParent.Equals(
                $existingParent,
                [StringComparison]::OrdinalIgnoreCase
            )
        ) {
            throw "supervisor log parent has no existing trusted ancestor: $parent"
        }
        $existingParent = $nextParent
    }
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $existingParent -ExpectedType Directory)
    foreach ($missingParent in $missingParents) {
        [void](New-Item `
            -ItemType Directory `
            -Path $missingParent `
            -ErrorAction Stop)
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $missingParent -ExpectedType Directory)
    }
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $parent -ExpectedType Directory)
    if (Test-Path -LiteralPath $fullPath) {
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $fullPath -ExpectedType Leaf)
    }
    # Prove the final durable append target is writable before any process or
    # task reconciliation. Opening an existing file is byte-inert; a missing
    # Apply log is created as an empty file before the mutation boundary.
    $stream = [IO.File]::Open(
        $fullPath,
        [IO.FileMode]::OpenOrCreate,
        [IO.FileAccess]::Write,
        [IO.FileShare]::ReadWrite
    )
    $stream.Dispose()
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $fullPath -ExpectedType Leaf)
}

function Resolve-WdSupervisorGitApplication {
    param([string] $ConfiguredPath = '')

    if ($ConfiguredPath) {
        $candidate = [IO.Path]::GetFullPath($ConfiguredPath)
        $command = Get-Command `
            -Name $candidate `
            -CommandType Application `
            -ErrorAction Stop
    }
    else {
        # An unconfigured lookup must name exactly one application: Git Bash puts
        # mingw64in ahead of cmd, and joining two sources is not a path.
        $commands = @(Get-Command `
            -Name 'git.exe' `
            -CommandType Application `
            -ErrorAction Stop)
        if ($commands.Count -ne 1) {
            throw 'supervisor Git lookup is ambiguous; configure watchers.git_executable'
        }
        $command = $commands[0]
        $candidate = [IO.Path]::GetFullPath([string]$command.Source)
    }
    if (
        -not ([IO.Path]::GetFullPath([string]$command.Source)).Equals(
            $candidate,
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        [IO.Path]::GetExtension($candidate) -cne '.exe'
    ) {
        throw 'supervisor Git command is not the configured application'
    }
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $candidate -ExpectedType Leaf)
    return $candidate
}

function Invoke-WdSupervisorGitCapture {
    param(
        [Parameter(Mandatory)] [string] $RepositoryRoot,
        [Parameter(Mandatory)] [string[]] $Arguments,
        [string] $GitExecutable = ''
    )

    $gitPath = Resolve-WdSupervisorGitApplication `
        -ConfiguredPath $GitExecutable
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
            & $gitPath --no-replace-objects -C $RepositoryRoot @Arguments 2>&1
        )
        $exitCode = $LASTEXITCODE
    }
    finally {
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
        throw (
            "supervisor Git probe failed (exit $exitCode): " +
            (@($output | ForEach-Object { [string]$_ }) -join "`n")
        )
    }
    return (@($output | ForEach-Object { [string]$_ }) -join "`n").Trim()
}

function Get-WdCanonicalTextGitBlobId {
    param([Parameter(Mandatory)] [string] $Path)

    $physical = [IO.File]::ReadAllBytes($Path)
    $canonical = New-Object 'System.Collections.Generic.List[byte]'
    for ($index = 0; $index -lt $physical.Length; $index += 1) {
        $value = [byte]$physical[$index]
        if ($value -eq 13) {
            if ($index + 1 -ge $physical.Length -or $physical[$index + 1] -ne 10) {
                throw 'watcher source contains a bare carriage return'
            }
            continue
        }
        $canonical.Add($value)
    }
    $canonicalBytes = $canonical.ToArray()
    $header = [Text.Encoding]::ASCII.GetBytes(
        "blob $($canonicalBytes.Length)`0"
    )
    $objectBytes = New-Object byte[] ($header.Length + $canonicalBytes.Length)
    [Array]::Copy($header, 0, $objectBytes, 0, $header.Length)
    [Array]::Copy(
        $canonicalBytes,
        0,
        $objectBytes,
        $header.Length,
        $canonicalBytes.Length
    )
    $sha = [Security.Cryptography.SHA1]::Create()
    try {
        return [BitConverter]::ToString(
            $sha.ComputeHash($objectBytes)
        ).Replace('-', '').ToLowerInvariant()
    }
    finally {
        $sha.Dispose()
    }
}

function Write-SupervisorLogLine {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $Line,
        [switch] $Apply
    )

    if (-not $Apply) { return }
    $fullPath = [IO.Path]::GetFullPath($Path)
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $fullPath -ExpectedType Leaf)
    Add-Content -LiteralPath $fullPath -Value $Line -Encoding UTF8
}

function Assert-WdSupervisorPathWithoutReparse {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [ValidateSet('Directory', 'Leaf')] [string] $ExpectedType
    )

    $candidate = [IO.Path]::GetFullPath($Path).TrimEnd('\')
    $root = [IO.Path]::GetPathRoot($candidate)
    if (-not (Test-Path -LiteralPath $root -PathType Container)) {
        throw "supervisor trusted path root is missing: $root"
    }
    $rootItem = Get-Item -LiteralPath $root -Force -ErrorAction Stop
    if (($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "supervisor trusted path root is a reparse point: $root"
    }
    $relative = $candidate.Substring($root.Length).TrimStart('\')
    $current = $root
    foreach ($segment in @($relative -split '\\')) {
        if (-not $segment) { continue }
        $current = Join-Path $current $segment
        if (-not (Test-Path -LiteralPath $current)) {
            throw "supervisor trusted path component is missing: $current"
        }
        $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "supervisor trusted path component is a reparse point: $current"
        }
    }
    $pathType = if ($ExpectedType -ceq 'Directory') { 'Container' } else { 'Leaf' }
    if (-not (Test-Path -LiteralPath $candidate -PathType $pathType)) {
        throw "supervisor trusted path has the wrong type: $candidate"
    }
    return $candidate
}

function Assert-WdRecoveryStatePaths {
    param(
        [Parameter(Mandatory)] [string] $RecoveryStateRoot,
        [Parameter(Mandatory)] [string] $WatcherConflictRoot,
        [bool] $ToolsEnabled,
        [string] $ToolsConflictPath = '',
        [string] $ToolsReadinessPath = ''
    )

    $recoveryFull = [IO.Path]::GetFullPath($RecoveryStateRoot).TrimEnd('\')
    if (-not (Split-Path -Parent ([IO.Path]::GetFullPath(
                    $WatcherConflictRoot
                ))).Equals(
            $recoveryFull,
            [StringComparison]::OrdinalIgnoreCase
        )) {
        throw 'watcher replacement conflict root is outside the recovery state root'
    }
    if ($ToolsEnabled -and (
            -not (Split-Path -Parent ([IO.Path]::GetFullPath(
                        $ToolsConflictPath
                    ))).Equals(
                $recoveryFull,
                [StringComparison]::OrdinalIgnoreCase
            ) -or
            -not (Split-Path -Parent ([IO.Path]::GetFullPath(
                        $ToolsReadinessPath
                    ))).Equals(
                $recoveryFull,
                [StringComparison]::OrdinalIgnoreCase
            )
        )) {
        throw 'Tools readiness or replacement conflict path is outside the recovery state root'
    }
}

function Resolve-OwnBundleGeneration {
    param(
        [Parameter(Mandatory)] [string] $ScriptRoot,
        [string] $GitExecutable = ''
    )

    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $ScriptRoot -ExpectedType Directory)
    $deploymentPath = Join-Path $ScriptRoot 'deployment-manifest.json'
    if (Test-Path -LiteralPath $deploymentPath -PathType Leaf) {
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $deploymentPath -ExpectedType Leaf)
        $expectedManifestHash = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
        $deploymentSnapshot = Read-Utf8SupervisorSnapshot -Path $deploymentPath
        $actualManifestHash = ([string]$deploymentSnapshot.Hash).ToUpperInvariant()
        if (
            $expectedManifestHash -cnotmatch '^[0-9A-Fa-f]{64}$' -or
            $actualManifestHash -cne $expectedManifestHash.ToUpperInvariant()
        ) {
            throw 'supervisor deployment manifest is not externally anchored'
        }
        $deployment = [string]$deploymentSnapshot.Text |
            ConvertFrom-Json -ErrorAction Stop
        $generation = ([string]$deployment.source_commit).ToLowerInvariant()
        $expectedHashProperty = $deployment.files.PSObject.Properties[
            'wd_supervisor.ps1'
        ]
        $scriptPath = Join-Path $ScriptRoot 'wd_supervisor.ps1'
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $scriptPath -ExpectedType Leaf)
        if (
            [int]$deployment.schema_version -ne 1 -or
            $generation -cnotmatch '^[0-9a-f]{40}$' -or
            [IO.Path]::GetFileName(
                [IO.Path]::GetFullPath($ScriptRoot).TrimEnd('\')
            ) -cne $generation -or
            $null -eq $expectedHashProperty -or
            (Get-FileHash -LiteralPath $scriptPath -Algorithm SHA256).Hash -cne
                [string]$expectedHashProperty.Value
        ) {
            throw 'supervisor deployment generation is not exact'
        }
        return $generation
    }

    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $generation = Invoke-WdSupervisorGitCapture `
            -RepositoryRoot $ScriptRoot `
            -Arguments @('rev-parse', '--verify', 'HEAD^{commit}') `
            -GitExecutable $GitExecutable
        $exitCode = 0
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    $generation = ([string]$generation).Trim().ToLowerInvariant()
    if ($exitCode -ne 0 -or $generation -cnotmatch '^[0-9a-f]{40}$') {
        throw 'supervisor source generation is not a full Git commit'
    }
    return $generation
}

function Assert-SupervisorBundleFileIntegrity {
    param([Parameter(Mandatory)] [string] $RelativePath)

    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $PSScriptRoot -ExpectedType Directory)
    $deploymentPath = Join-Path $PSScriptRoot 'deployment-manifest.json'
    if (-not (Test-Path -LiteralPath $deploymentPath -PathType Leaf)) {
        return
    }
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $deploymentPath -ExpectedType Leaf)
    $expectedManifestHash = [string]$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
    $deploymentSnapshot = Read-Utf8SupervisorSnapshot -Path $deploymentPath
    if (
        $expectedManifestHash -cnotmatch '^[0-9A-Fa-f]{64}$' -or
        [string]$deploymentSnapshot.Hash -cne
            $expectedManifestHash.ToUpperInvariant()
    ) {
        throw 'supervisor deployment manifest changed after external attestation'
    }
    $manifestRelative = $RelativePath.Replace('\', '/').TrimStart('/')
    if (
        [IO.Path]::IsPathRooted($RelativePath) -or
        $manifestRelative -match '(^|/)\.\.(/|$)'
    ) {
        throw "unsafe supervisor bundle dependency path: $RelativePath"
    }
    $deployment = [string]$deploymentSnapshot.Text |
        ConvertFrom-Json -ErrorAction Stop
    $hashProperty = $deployment.files.PSObject.Properties[$manifestRelative]
    $candidate = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot $RelativePath))
    $bundlePrefix = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\') + '\'
    if (
        -not $candidate.StartsWith(
            $bundlePrefix,
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        $null -eq $hashProperty
    ) {
        throw "supervisor bundle dependency hash mismatch: $manifestRelative"
    }
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $candidate -ExpectedType Leaf)
    if (
        (Get-FileHash -LiteralPath $candidate -Algorithm SHA256).Hash -cne
            [string]$hashProperty.Value
    ) {
        throw "supervisor bundle dependency hash mismatch: $manifestRelative"
    }
}

function Assert-MachineToolsConfigExact {
    param([Parameter(Mandatory)] [string] $MachineConfigPath)

    Assert-SupervisorBundleFileIntegrity `
        -RelativePath 'wd_supervisor_loop.json'
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $MachineConfigPath -ExpectedType Leaf)
    $bundledConfigPath = Join-Path $PSScriptRoot 'wd_supervisor_loop.json'
    if (
        -not (Test-Path -LiteralPath $MachineConfigPath -PathType Leaf) -or
        (Get-FileHash -LiteralPath $MachineConfigPath -Algorithm SHA256).Hash -cne
            (Get-FileHash -LiteralPath $bundledConfigPath -Algorithm SHA256).Hash
    ) {
        throw 'machine Tools config differs from the externally anchored bundle'
    }
}

function Test-WdTrustedInstalledPowerShellExecutable {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $ProcessName
    )

    try {
        $full = [IO.Path]::GetFullPath($Path)
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $full -ExpectedType Leaf)
        $leaf = [IO.Path]::GetFileName($full)
        if (-not $leaf.Equals(
                $ProcessName,
                [StringComparison]::OrdinalIgnoreCase
            )) {
            return $false
        }
        $systemWindowsPowerShell = [IO.Path]::GetFullPath(
            (Join-Path ([Environment]::SystemDirectory) `
                'WindowsPowerShell\v1.0\powershell.exe')
        )
        if ($leaf -ieq 'powershell.exe') {
            return $full.Equals(
                $systemWindowsPowerShell,
                [StringComparison]::OrdinalIgnoreCase
            )
        }
        if ($leaf -ine 'pwsh.exe') { return $false }

        $programFiles = [Environment]::GetFolderPath(
            [Environment+SpecialFolder]::ProgramFiles
        )
        if ([string]::IsNullOrWhiteSpace($programFiles)) { return $false }
        $programFilesFull = [IO.Path]::GetFullPath($programFiles).TrimEnd('\')
        $msiPrefix = Join-Path $programFilesFull 'PowerShell'
        $storePrefix = Join-Path $programFilesFull 'WindowsApps'
        if ($full.StartsWith(
                $msiPrefix.TrimEnd('\') + '\',
                [StringComparison]::OrdinalIgnoreCase
            )) {
            $relative = $full.Substring($msiPrefix.TrimEnd('\').Length + 1)
            return $relative -cmatch '^[0-9][0-9A-Za-z.-]*\\pwsh\.exe$'
        }
        if ($full.StartsWith(
                $storePrefix.TrimEnd('\') + '\',
                [StringComparison]::OrdinalIgnoreCase
            )) {
            $relative = $full.Substring($storePrefix.TrimEnd('\').Length + 1)
            return $relative -cmatch (
                '^Microsoft\.PowerShell_[0-9A-Za-z._-]+\\pwsh\.exe$'
            )
        }
        return $false
    }
    catch {
        return $false
    }
}

function Resolve-PowerShellChildHost {
    param([Parameter(Mandatory)] [string] $Policy)

    if ($Policy -cne 'system_windows_powershell_v1') {
        throw "unsupported watcher child-host policy: $Policy"
    }
    $candidate = [IO.Path]::GetFullPath(
        (Join-Path ([Environment]::SystemDirectory) `
            'WindowsPowerShell\v1.0\powershell.exe')
    )
    if (-not (Test-WdTrustedInstalledPowerShellExecutable `
            -Path $candidate -ProcessName 'powershell.exe')) {
        throw 'configured watcher child host is not trusted Windows PowerShell'
    }
    return $candidate
}

function Test-TextContains {
    param(
        [AllowEmptyString()] [string] $Text,
        [Parameter(Mandatory)] [string] $Expected
    )
    return $Text.IndexOf($Expected, [StringComparison]::OrdinalIgnoreCase) -ge 0
}

function Test-NamedCommandLineArgument {
    param(
        [AllowEmptyString()] [string] $CommandLine,
        [ValidateSet('Auto', 'WindowsPowerShell', 'Pwsh')]
        [string] $HostKind = 'Auto',
        [Parameter(Mandatory)] [string] $Name,
        [Parameter(Mandatory)] [string] $Value
    )

    $invocation = Get-WdPowerShellFileInvocation `
        -CommandLine $CommandLine `
        -HostKind $HostKind
    if ($null -eq $invocation) { return $false }
    if ($Name -ieq 'File') {
        return ([string]$invocation.script_path).Equals(
            $Value,
            [StringComparison]::OrdinalIgnoreCase
        )
    }
    $arguments = @($invocation.arguments)
    for ($index = [int]$invocation.file_index + 2;
         $index -lt $arguments.Count - 1;
         $index++) {
        if (Test-WdPowerShellSwitchToken -Token ([string]$arguments[$index]) -Name $Name) {
            return ([string]$arguments[$index + 1]).Equals(
                $Value,
                [StringComparison]::OrdinalIgnoreCase
            )
        }
    }
    return $false
}

function Test-WdWatcherScriptArgument {
    param(
        [AllowEmptyString()] [string] $CommandLine,
        [ValidateSet('Auto', 'WindowsPowerShell', 'Pwsh')]
        [string] $HostKind = 'Auto',
        [Parameter(Mandatory)]
        [ValidateSet('Agent', 'RuntimeRoot')]
        [string] $Name,
        [Parameter(Mandatory)] [string] $Value
    )

    $invocation = Get-WdPowerShellFileInvocation `
        -CommandLine $CommandLine `
        -HostKind $HostKind
    if ($null -eq $invocation) { return $false }
    $prefixPattern = if ($Name -ceq 'Agent') {
        'a(?:g(?:e(?:n(?:t)?)?)?)?'
    } else {
        'ru(?:n(?:t(?:i(?:m(?:e(?:r(?:o(?:o(?:t)?)?)?)?)?)?)?)?)?'
    }
    $arguments = @($invocation.arguments)
    for ($index = [int]$invocation.file_index + 2;
         $index -lt $arguments.Count;
         $index++) {
        $token = [string]$arguments[$index]
        $colonPattern = (
            '^(?i:[\-\u2013\u2014\u2015]{0}:(?<value>.*))$' -f
                $prefixPattern
        )
        if ($token -match $colonPattern) {
            return ([string]$Matches['value']).Equals(
                $Value,
                [StringComparison]::OrdinalIgnoreCase
            )
        }
        $separatePattern = (
            '^(?i:[\-\u2013\u2014\u2015]{0})$' -f $prefixPattern
        )
        if ($token -match $separatePattern) {
            if ($index + 1 -ge $arguments.Count) { return $false }
            return ([string]$arguments[$index + 1]).Equals(
                $Value,
                [StringComparison]::OrdinalIgnoreCase
            )
        }
    }
    return $false
}

function Get-WdWatcherReconcileMutexName {
    param([Parameter(Mandatory)] [string] $RuntimeRoot)

    $normalized = [IO.Path]::GetFullPath($RuntimeRoot).TrimEnd(
        [char[]]@('\', '/')
    ).ToUpperInvariant()
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = [BitConverter]::ToString(
            $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($normalized))
        ).Replace('-', '')
    }
    finally {
        $sha.Dispose()
    }
    return "Global\WaggleDanceWatcherReconcileV1-$digest"
}

function Invoke-WdWatcherReconcileLocked {
    param(
        [Parameter(Mandatory)] [string] $RuntimeRoot,
        [Parameter(Mandatory)] [scriptblock] $Action
    )

    $mutex = $null
    $acquired = $false
    try {
        $mutex = [Threading.Mutex]::new(
            $false,
            (Get-WdWatcherReconcileMutexName -RuntimeRoot $RuntimeRoot)
        )
        try {
            $acquired = $mutex.WaitOne(0)
        }
        catch [Threading.AbandonedMutexException] {
            $acquired = $true
        }
        if (-not $acquired) { return $false }
        $null = & $Action
        return $true
    }
    finally {
        try {
            if ($acquired -and $null -ne $mutex) {
                $mutex.ReleaseMutex()
            }
        }
        finally {
            if ($null -ne $mutex) {
                $mutex.Dispose()
            }
        }
    }
}

function Get-WdToolsReconcileMutexName {
    param([Parameter(Mandatory)] [string] $RuntimeRoot)

    $normalized = [IO.Path]::GetFullPath($RuntimeRoot).TrimEnd(
        [char[]]@('\', '/')
    ).ToUpperInvariant()
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = [BitConverter]::ToString(
            $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($normalized))
        ).Replace('-', '')
    }
    finally {
        $sha.Dispose()
    }
    return "Global\WaggleDanceToolsReconcileV1-$digest"
}

function Invoke-WdToolsReconcileLocked {
    param(
        [Parameter(Mandatory)] [string] $RuntimeRoot,
        [Parameter(Mandatory)] [scriptblock] $Action
    )

    $mutex = $null
    $acquired = $false
    try {
        $mutex = [Threading.Mutex]::new(
            $false,
            (Get-WdToolsReconcileMutexName -RuntimeRoot $RuntimeRoot)
        )
        try {
            $acquired = $mutex.WaitOne(0)
        }
        catch [Threading.AbandonedMutexException] {
            $acquired = $true
        }
        if (-not $acquired) { return $false }
        $null = & $Action
        return $true
    }
    finally {
        try {
            if ($acquired -and $null -ne $mutex) {
                $mutex.ReleaseMutex()
            }
        }
        finally {
            if ($null -ne $mutex) {
                $mutex.Dispose()
            }
        }
    }
}

function Initialize-WdSupervisorCommandLineParser {
    if ('WaggleDance.WdSupervisorCommandLineV1.NativeMethods' -as [type]) {
        return
    }
    Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

namespace WaggleDance.WdSupervisorCommandLineV1
{
    public static class NativeMethods
    {
        [DllImport("shell32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr CommandLineToArgvW(
            string commandLine,
            out int argumentCount);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern IntPtr LocalFree(IntPtr memory);

        public static string[] Split(string commandLine)
        {
            int argumentCount;
            IntPtr memory = CommandLineToArgvW(commandLine, out argumentCount);
            if (memory == IntPtr.Zero)
            {
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
            try
            {
                string[] arguments = new string[argumentCount];
                for (int index = 0; index < argumentCount; index++)
                {
                    IntPtr item = Marshal.ReadIntPtr(memory, index * IntPtr.Size);
                    arguments[index] = Marshal.PtrToStringUni(item);
                }
                return arguments;
            }
            finally
            {
                LocalFree(memory);
            }
        }
    }
}
'@
}

function ConvertFrom-WdWindowsCommandLine {
    param([AllowEmptyString()] [string] $CommandLine)

    if ([string]::IsNullOrWhiteSpace($CommandLine)) { return @() }
    Initialize-WdSupervisorCommandLineParser
    return @(
        [WaggleDance.WdSupervisorCommandLineV1.NativeMethods]::Split(
            $CommandLine
        )
    )
}

function Test-WdPowerShellSwitchToken {
    param(
        [AllowEmptyString()] [string] $Token,
        [Parameter(Mandatory)] [string] $Name
    )

    return $Token -match (
        '^(?i:[\-/\u2013\u2014\u2015]{0})$' -f
            [Regex]::Escape($Name)
    )
}

function Test-WdPowerShellHostOptionToken {
    param(
        [AllowEmptyString()] [string] $Token,
        [Parameter(Mandatory)]
        [ValidateSet('WindowsPowerShell', 'Pwsh')]
        [string] $HostKind,
        [Parameter(Mandatory)]
        [ValidateSet(
            'NoProfile',
            'NoLogo',
            'NonInteractive',
            'NoExit',
            'NoProfileLoadTime',
            'Sta',
            'Mta',
            'Login',
            'Interactive',
            'ExecutionPolicy',
            'WindowStyle',
            'WorkingDirectory',
            'InputFormat',
            'OutputFormat',
            'Version',
            'PSConsoleFile',
            'ConfigurationFile',
            'CustomPipeName',
            'SettingsFile',
            'EncodedCommand'
        )]
        [string] $Name
    )

    if ($Token -cnotmatch '^(?i:(?<introducer>[\-/\u2013\u2014\u2015])(?<body>[a-z]+))$') {
        return $false
    }
    $introducer = [string]$Matches['introducer']
    $body = ([string]$Matches['body']).ToLowerInvariant()
    $canonical = $Name.ToLowerInvariant()
    switch ($Name) {
        'NoProfile' {
            return $body.Length -ge 3 -and $canonical.StartsWith($body)
        }
        'NoLogo' {
            return $body.Length -ge 3 -and $canonical.StartsWith($body)
        }
        'NonInteractive' {
            return $body.Length -ge 4 -and $canonical.StartsWith($body)
        }
        'NoExit' {
            return $body.Length -ge 3 -and $canonical.StartsWith($body)
        }
        'NoProfileLoadTime' {
            return $HostKind -ceq 'Pwsh' -and $body -ceq $canonical
        }
        'Sta' {
            if ($HostKind -ceq 'WindowsPowerShell') {
                return $body -in @('st', 'sta')
            }
            return $body -ceq 'sta'
        }
        'Mta' { return $body -ceq 'mta' }
        'Login' {
            return $HostKind -ceq 'Pwsh' -and
                $body.Length -ge 1 -and $canonical.StartsWith($body)
        }
        'Interactive' {
            return $HostKind -ceq 'Pwsh' -and
                $body.Length -ge 1 -and $canonical.StartsWith($body)
        }
        'ExecutionPolicy' {
            return $body -ceq 'ep' -or (
                $body.Length -ge 2 -and $canonical.StartsWith($body)
            )
        }
        'WindowStyle' {
            return $body.Length -ge 1 -and $canonical.StartsWith($body)
        }
        'WorkingDirectory' {
            return $body -ceq 'wd' -or (
                $body.Length -ge 2 -and $canonical.StartsWith($body)
            )
        }
        'InputFormat' {
            $minimum = if ($HostKind -ceq 'WindowsPowerShell') { 1 } else { 3 }
            return $body -ceq 'if' -or (
                $body.Length -ge $minimum -and $canonical.StartsWith($body)
            )
        }
        'OutputFormat' {
            return $body -ceq 'of' -or (
                $body.Length -ge 1 -and $canonical.StartsWith($body)
            )
        }
        'Version' {
            return $HostKind -ceq 'WindowsPowerShell' -and
                $introducer -cne '/' -and
                $body.Length -ge 1 -and $canonical.StartsWith($body)
        }
        'PSConsoleFile' {
            return $HostKind -ceq 'WindowsPowerShell' -and
                $introducer -cne '/' -and
                $body.Length -ge 1 -and $canonical.StartsWith($body)
        }
        'ConfigurationFile' {
            return $HostKind -ceq 'Pwsh' -and $body -ceq $canonical
        }
        'CustomPipeName' {
            return $HostKind -ceq 'Pwsh' -and
                $body.Length -ge 3 -and $canonical.StartsWith($body)
        }
        'SettingsFile' {
            return $HostKind -ceq 'Pwsh' -and
                $body.Length -ge 8 -and $canonical.StartsWith($body)
        }
        'EncodedCommand' {
            return $body -ceq 'ec' -or (
                $body.Length -ge 1 -and $canonical.StartsWith($body)
            )
        }
    }
    return $false
}

function Test-WdPowerShellFileSwitchToken {
    param([AllowEmptyString()] [string] $Token)

    return $Token -match '^(?i:[\-/\u2013\u2014\u2015]f(?:i(?:l(?:e)?)?)?)$'
}

function Get-WdPowerShellHostKind {
    param([AllowEmptyString()] [string] $ExecutableToken)

    try {
        $leaf = [IO.Path]::GetFileName($ExecutableToken)
    }
    catch {
        return ''
    }
    if ($leaf -match '^(?i:powershell)\.exe$') { return 'WindowsPowerShell' }
    if ($leaf -match '^(?i:pwsh)\.exe$') { return 'Pwsh' }
    return ''
}

function Test-WdEncodedCommandValue {
    param([AllowEmptyString()] [string] $Value)

    try {
        # Both supported hosts continue to a following -File even for Base64
        # payloads that are not strict UTF-16. Mirror their lexical admission:
        # syntactically valid Base64 is enough for conservative discovery.
        [void][Convert]::FromBase64String($Value)
        return $true
    }
    catch {
        return $false
    }
}

function Get-WdPowerShellFileInvocation {
    param(
        [AllowEmptyString()] [string] $CommandLine,
        [ValidateSet('Auto', 'WindowsPowerShell', 'Pwsh')]
        [string] $HostKind = 'Auto'
    )

    $arguments = @(ConvertFrom-WdWindowsCommandLine -CommandLine $CommandLine)
    if ($arguments.Count -lt 2) { return $null }
    # A ValidateSet attribute also validates later assignments to a parameter
    # variable. Keep an unvalidated local for conservative auto-detection so
    # an unrecognized executable returns no match instead of terminating the
    # entire supervisor report.
    $effectiveHostKind = $HostKind
    if ($effectiveHostKind -ceq 'Auto') {
        $effectiveHostKind = Get-WdPowerShellHostKind `
            -ExecutableToken ([string]$arguments[0])
    }
    if ($effectiveHostKind -notin @('WindowsPowerShell', 'Pwsh')) {
        return $null
    }

    $index = 1
    $encodedPrelude = $false
    while ($index -lt $arguments.Count) {
        $token = [string]$arguments[$index]
        if (
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'NoProfile') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'NoLogo') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'NonInteractive') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'NoExit') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'NoProfileLoadTime') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'Sta') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'Mta') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'Login') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'Interactive')
        ) {
            $index++
            continue
        }
        if (
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'ExecutionPolicy') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'WindowStyle') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'WorkingDirectory') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'InputFormat') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'OutputFormat') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'ConfigurationFile') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'CustomPipeName') -or
            (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'SettingsFile')
        ) {
            if ($index + 1 -ge $arguments.Count) { return $null }
            $index += 2
            continue
        }
        if (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'Version') {
            # Windows PowerShell accepts -Version only as the first host option.
            if ($index -ne 1 -or $index + 1 -ge $arguments.Count) {
                return $null
            }
            $index += 2
            continue
        }
        if (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'PSConsoleFile') {
            # Windows PowerShell accepts -PSConsoleFile only as the first host option.
            if ($index -ne 1 -or $index + 1 -ge $arguments.Count) {
                return $null
            }
            $index += 2
            continue
        }
        if (Test-WdPowerShellHostOptionToken -Token $token -HostKind $effectiveHostKind -Name 'EncodedCommand') {
            if (
                $index + 1 -ge $arguments.Count -or
                -not (Test-WdEncodedCommandValue -Value ([string]$arguments[$index + 1]))
            ) {
                return $null
            }
            $encodedPrelude = $true
            $index += 2
            continue
        }
        if (Test-WdPowerShellFileSwitchToken -Token $token) {
            if ($index + 1 -ge $arguments.Count) { return $null }
            return [pscustomobject]@{
                arguments = $arguments
                file_index = $index
                file_token = $token
                script_path = [string]$arguments[$index + 1]
            }
        }
        if (
            $token -notmatch '^[\-/\u2013\u2014\u2015]' -and
            [IO.Path]::GetExtension($token) -ieq '.ps1'
        ) {
            if ($encodedPrelude -and $effectiveHostKind -ceq 'WindowsPowerShell') {
                # WinPS continues to explicit -File after EncodedCommand but
                # consumes a following bare script token as payload instead.
                return $null
            }
            # Both supported hosts accept a script path without an explicit
            # -File selector. Model it for conflict detection, never health.
            return [pscustomobject]@{
                arguments = $arguments
                file_index = $index - 1
                file_token = ''
                script_path = $token
            }
        }
        # An unknown host option or a command payload before the script means
        # this is not a proven File-mode watcher invocation.
        return $null
    }
    return $null
}

function Test-NamedCommandLineLeafArgument {
    param(
        [AllowEmptyString()] [string] $CommandLine,
        [ValidateSet('Auto', 'WindowsPowerShell', 'Pwsh')]
        [string] $HostKind = 'Auto',
        [Parameter(Mandatory)] [string] $Name,
        [Parameter(Mandatory)] [string] $Leaf
    )

    if ($Name -ine 'File') { return $false }
    $invocation = Get-WdPowerShellFileInvocation `
        -CommandLine $CommandLine `
        -HostKind $HostKind
    if ($null -eq $invocation) { return $false }
    return [IO.Path]::GetFileName([string]$invocation.script_path).Equals(
        $Leaf,
        [StringComparison]::OrdinalIgnoreCase
    )
}

function Assert-WdToolsLauncherGeneration {
    param([object[]] $Processes, [string[]] $AllowedPaths)
    foreach ($process in $Processes) {
        if ([string]$process.Name -notmatch '^(?i:powershell|pwsh)\.exe$') { continue }
        $kind = if ([string]$process.Name -ieq 'powershell.exe') { 'WindowsPowerShell' } else { 'Pwsh' }
        $invocation = Get-WdPowerShellFileInvocation -CommandLine ([string]$process.CommandLine) -HostKind $kind
        if ($null -eq $invocation) { continue }
        $path = [string]$invocation.script_path
        if ([IO.Path]::GetFileName($path) -ine 'start-wd-tools-consumer.ps1') { continue }
        # An installed bundle update changes the exact launcher path. A live
        # older launcher still owns its conversation; never treat it as absent.
        # Discovery is deliberately conservative and grants no kill authority.
        if ($path -notin $AllowedPaths) {
            throw "CONFLICT existing Tools launcher PID $($process.ProcessId) uses another bundle/path ($path); preserve its conversation and perform a controlled handoff before restore"
        }
    }
}

function Get-WdSupervisorIndexedWatchers {
    param([string]$ContextPath, [string]$ContextSha256, [string[]]$Agents)

    Assert-WdExactWatcherAgentSet -Agents $Agents
    if ($ContextPath -notmatch '\A[A-Za-z]:[\\/]' -or $ContextSha256 -notmatch '\A[0-9a-f]{64}\z') {
        throw 'Indexed supervisor wake requires an absolute context path and SHA-256'
    }
    $contextFile = Assert-WdSupervisorPathWithoutReparse -Path $ContextPath -ExpectedType Leaf
    if ((Get-Item -LiteralPath $contextFile).Length -gt 65536) { throw 'Indexed watcher context is too large' }
    $snapshot = Read-Utf8SupervisorSnapshot -Path $contextFile
    if ($snapshot.Hash -ine $ContextSha256) { throw 'Indexed watcher context hash mismatch' }
    $context = ConvertFrom-Json -InputObject $snapshot.Text -ErrorAction Stop
    if ($context.schema -cne 'wd.supervised-wake.v1' -or
        $context.fleet_directory -isnot [string] -or $context.fleet_directory -notmatch '\A[A-Za-z]:[\\/]' -or
        $context.fleet_run_id -isnot [string] -or $context.fleet_run_id.Length -gt 128 -or
        $context.log_generation -isnot [string] -or $context.log_generation -cnotmatch '\A[0-9a-f]{32}\z' -or
        $context.lanes -isnot [array] -or $context.lanes.Count -ne $Agents.Count) {
        throw 'Invalid indexed watcher context'
    }
    $fleetDirectory = Assert-WdSupervisorPathWithoutReparse -Path $context.fleet_directory -ExpectedType Directory
    $fleetPin = $context.PSObject.Properties['fleet_record_sha256']
    $pinOptions = @{}
    if ($fleetPin) {
        if ($fleetPin.Value -isnot [string] -or $fleetPin.Value -notmatch '\A[0-9a-f]{64}\z') { throw 'Invalid fleet record hash' }
        $pinOptions.ExpectedSha256 = $fleetPin.Value
    }
    $fleet = Read-WdWakeFleetJson (Join-Path $fleetDirectory 'wake-fleet.json') 65536 @pinOptions
    $log = Read-WdWakeFleetJson (Join-Path $fleetDirectory 'wake-log-generation.json') 4096
    if ($fleet.schema -cne 'wd.wake-fleet.v1' -or $fleet.fleet_run_id -cne $context.fleet_run_id -or
        [IO.Path]::GetFileName($fleetDirectory) -cne $context.fleet_run_id -or
        $log.generation -cne $context.log_generation) {
        throw 'Indexed watcher context does not match the fleet run and log generation'
    }

    $indexed = @{}
    $directories = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($lane in $context.lanes) {
        $agent = $lane.agent
        if ($agent -isnot [string] -or $agent -cnotin $Agents -or $indexed.ContainsKey($agent) -or
            $lane.lane_directory -isnot [string] -or $lane.lane_directory -notmatch '\A[A-Za-z]:[\\/]' -or
            $lane.session_generation -isnot [string] -or $lane.session_generation -cnotmatch '\A[a-zA-Z0-9._-]{1,128}\z') {
            throw 'Invalid or duplicate indexed watcher lane'
        }
        $laneDirectory = Assert-WdSupervisorPathWithoutReparse -Path $lane.lane_directory -ExpectedType Directory
        $registered = @($fleet.lanes | Where-Object { $_.agent -ceq $agent })
        if ($registered.Count -ne 1 -or $registered[0].folder -ine $laneDirectory -or
            -not $directories.Add($laneDirectory)) {
            throw "Indexed watcher lane directory is not unique and registered: $agent"
        }
        $nativeMonitorOwner = $false
        $owner = $registered[0].PSObject.Properties['wake_owner']
        if ($owner) {
            if ($owner.Value -isnot [string] -or $owner.Value -cne 'native_monitor' -or
                -not $fleetPin -or -not $fleet.PSObject.Properties['startup_cursor'] -or
                $fleet.startup_cursor -isnot [pscustomobject] -or
                -not $fleet.PSObject.Properties['index_publication'] -or $fleet.index_publication -cne 'wd.wake-index-state.v1' -or
                $agent -ceq 'codex-tools-1' -or
                $lane.session_generation -cne $context.fleet_run_id) {
                throw "Invalid native Monitor reservation for $agent"
            }
            $nativeMonitorOwner = $true
        }
        $readyPath = Join-Path $fleetDirectory ("watcher-$agent-$($lane.session_generation).ready")
        $indexed[$agent] = [pscustomobject]@{
            NativeMonitorOwner = $nativeMonitorOwner
            Arguments = @('-WakeFleetDirectory', $fleetDirectory, '-WakeLaneDirectory', $laneDirectory,
                '-WakeFleetRunId', $context.fleet_run_id, '-WakeLogGeneration', $context.log_generation,
                '-WakeSessionGeneration', $lane.session_generation, '-ReadyPath', $readyPath)
            LaneDirectory = $laneDirectory
            FleetRunId = $context.fleet_run_id
            ReadyPath = $readyPath
        }
        if ($fleetPin) { $indexed[$agent].Arguments += @('-WakeFleetRecordSha256', $fleetPin.Value) }
    }
    return $indexed
}

function Test-WdSupervisorIndexedWatcherReady {
    param([int]$ProcessId, [string]$Agent, [Parameter(Mandatory)]$Indexed)

    $process = $null
    try {
        $leasePath = Assert-WdSupervisorPathWithoutReparse -Path (Join-Path $Indexed.LaneDirectory 'wake-waiter-lease.json') -ExpectedType Leaf
        $lockPath = Assert-WdSupervisorPathWithoutReparse -Path (Join-Path $Indexed.LaneDirectory 'wake-waiter.lock') -ExpectedType Leaf
        $readyPath = Assert-WdSupervisorPathWithoutReparse -Path $Indexed.ReadyPath -ExpectedType Leaf
        $read = Read-WdWakeWaiterLease -LeasePath $leasePath -Agent $Agent
        if ($read.status -cne 'ok' -or $read.lease.pid -ne $ProcessId -or
            $read.lease.fleet_run_id -cne $Indexed.FleetRunId -or $read.lease.state -cne 'waiting' -or
            (Test-WdWakeWaiterLock -LockPath $lockPath) -cne 'held' -or
            (Test-WdWakeLockOwnerIsLease -Owner (Read-WdWakeWaiterLockOwner -LockPath $lockPath) -Lease $read.lease -ToleranceSeconds 0) -cne 'match' -or
            (Get-Item -LiteralPath $readyPath).Length -gt 128) {
            return $false
        }
        $ready = ConvertTo-WdWakeGuardUtc ([IO.File]::ReadAllText($readyPath))
        if ($null -eq $ready -or $ready -le $read.lease.waiter_started_utc -or $ready -gt [datetime]::UtcNow) {
            return $false
        }
        $process = Get-Process -Id $ProcessId -ErrorAction Stop
        return (-not $process.HasExited -and $process.StartTime.ToUniversalTime() -eq $read.lease.process_start_utc)
    } catch { return $false }
    finally { if ($null -ne $process) { $process.Dispose() } }
}

function Start-WdSupervisorWatcherProcess {
    param([string]$HostPath, [string]$ScriptPath, [string]$Agent, [string]$RuntimeRoot, [string]$BundleRoot, $Indexed)

    $arguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $ScriptPath,
        '-Agent', $Agent, '-RuntimeRoot', $RuntimeRoot)
    $launch = @{HostPath = $HostPath; ArgumentList = $arguments; Name = "watcher:$Agent"}
    if ($null -ne $Indexed) {
        if (Get-Item -LiteralPath $Indexed.ReadyPath -Force -ErrorAction SilentlyContinue) {
            [void](Assert-WdSupervisorPathWithoutReparse -Path $Indexed.ReadyPath -ExpectedType Leaf)
        }
        $launch.ArgumentList += $Indexed.Arguments
        $launch.EnvironmentOverrides = @{
            WD_BRIDGE_BUNDLE_ROOT = $BundleRoot
            WD_BRIDGE_PYTHON_WRAPPER = Join-Path $BundleRoot 'Invoke-WdBridgePython.ps1'
        }
    }
    Invoke-WithChildIdentity $Agent $RuntimeRoot { Start-OutOfTaskJobPowerShell @launch }
}

function Test-WdCanonicalWatcherProcess {
    param(
        [Parameter(Mandatory)] $Process,
        [Parameter(Mandatory)] [string] $ExpectedExecutable,
        [Parameter(Mandatory)] [string] $ScriptPath,
        [Parameter(Mandatory)] [string] $Agent,
        [Parameter(Mandatory)] [string] $RuntimeRoot,
        $Indexed
    )

    try {
        $actualExecutable = [IO.Path]::GetFullPath(
            [string]$Process.ExecutablePath
        )
        $expectedExecutableFull = [IO.Path]::GetFullPath($ExpectedExecutable)
    }
    catch {
        return $false
    }
    if (
        -not $actualExecutable.Equals(
            $expectedExecutableFull,
            [StringComparison]::OrdinalIgnoreCase
        )
    ) {
        return $false
    }
    $hostKind = if ([string]$Process.Name -ieq 'powershell.exe') {
        'WindowsPowerShell'
    } elseif ([string]$Process.Name -ieq 'pwsh.exe') {
        'Pwsh'
    } else {
        return $false
    }
    $invocation = Get-WdPowerShellFileInvocation `
        -CommandLine ([string]$Process.CommandLine) `
        -HostKind $hostKind
    if ($null -eq $invocation) { return $false }
    $arguments = @($invocation.arguments)
    $extra = @()
    if ($null -ne $Indexed) { $extra = $Indexed.Arguments }
    if ($arguments.Count -ne (10 + $extra.Count)) { return $false }
    for ($i = 0; $i -lt $extra.Count; $i++) {
        if ([string]$arguments[10 + $i] -cne [string]$extra[$i]) { return $false }
    }
    return (
        [string]$arguments[1] -ceq '-NoProfile' -and
        [string]$arguments[2] -ceq '-ExecutionPolicy' -and
        [string]$arguments[3] -ceq 'Bypass' -and
        [string]$arguments[4] -ceq '-File' -and
        ([string]$arguments[5]).Equals(
            $ScriptPath,
            [StringComparison]::OrdinalIgnoreCase
        ) -and
        [string]$arguments[6] -ceq '-Agent' -and
        [string]$arguments[7] -ceq $Agent -and
        [string]$arguments[8] -ceq '-RuntimeRoot' -and
        ([string]$arguments[9]).Equals(
            $RuntimeRoot,
            [StringComparison]::OrdinalIgnoreCase
        )
    )
}

function Test-WdReplaceableStaleWatcherProcess {
    param(
        [Parameter(Mandatory)] $Process,
        [Parameter(Mandatory)] [string] $ExpectedExecutable,
        [Parameter(Mandatory)] [string] $CurrentScriptPath,
        [Parameter(Mandatory)] [string] $Agent,
        [Parameter(Mandatory)] [string] $RuntimeRoot,
        [Parameter(Mandatory)] [string] $BundleParent,
        [Parameter(Mandatory)] [string] $SourceRepositoryRoot,
        [Parameter(Mandatory)] [string] $GitExecutable
    )

    try {
        $actualExecutable = [IO.Path]::GetFullPath(
            [string]$Process.ExecutablePath
        )
        $currentScriptFull = [IO.Path]::GetFullPath($CurrentScriptPath)
        $bundleParentFull = [IO.Path]::GetFullPath($BundleParent).TrimEnd('\')
        $sourceRepositoryFull = [IO.Path]::GetFullPath(
            $SourceRepositoryRoot
        ).TrimEnd('\')
    }
    catch {
        return $false
    }
    $expectedProcessName = [IO.Path]::GetFileName($ExpectedExecutable)
    if (
        -not (Test-WdTrustedInstalledPowerShellExecutable `
            -Path $ExpectedExecutable -ProcessName $expectedProcessName) -or
        -not (Test-WdTrustedInstalledPowerShellExecutable `
            -Path $actualExecutable -ProcessName ([string]$Process.Name))
    ) {
        return $false
    }
    $hostKind = if ([string]$Process.Name -ieq 'powershell.exe') {
        'WindowsPowerShell'
    } elseif ([string]$Process.Name -ieq 'pwsh.exe') {
        'Pwsh'
    } else {
        return $false
    }
    $invocation = Get-WdPowerShellFileInvocation `
        -CommandLine ([string]$Process.CommandLine) `
        -HostKind $hostKind
    if ($null -eq $invocation) { return $false }
    $arguments = @($invocation.arguments)
    if ($arguments.Count -ne 10) { return $false }
    try {
        $staleScriptFull = [IO.Path]::GetFullPath([string]$arguments[5])
    }
    catch {
        return $false
    }
    if (
        $staleScriptFull.Equals(
            $currentScriptFull,
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        [IO.Path]::GetFileName($staleScriptFull) -cne 'Watch-Bridge.ps1'
    ) {
        return $false
    }
    $bundlePrefix = $bundleParentFull + '\'
    if (-not $staleScriptFull.StartsWith(
            $bundlePrefix,
            [StringComparison]::OrdinalIgnoreCase
        )) {
        return $false
    }
    $relativeToBundleParent = $staleScriptFull.Substring($bundlePrefix.Length)
    if (
        $relativeToBundleParent -cnotmatch (
            '^(?<generation>[0-9a-f]{40})\\tools-bootstrap\\' +
            '\.agent-bridge\\bin\\Watch-Bridge\.ps1$'
        )
    ) {
        return $false
    }
    $staleGeneration = [string]$Matches['generation']
    $staleBundleRoot = Join-Path $bundleParentFull $staleGeneration
    $staleDeploymentPath = Join-Path $staleBundleRoot 'deployment-manifest.json'
    try {
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $staleBundleRoot -ExpectedType Directory)
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $staleDeploymentPath -ExpectedType Leaf)
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $staleScriptFull -ExpectedType Leaf)
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $sourceRepositoryFull -ExpectedType Directory)
        $staleDeploymentSnapshot = Read-Utf8SupervisorSnapshot `
            -Path $staleDeploymentPath
        $staleDeployment = $staleDeploymentSnapshot.Text |
            ConvertFrom-Json -ErrorAction Stop
        $staleRelative = 'tools-bootstrap/.agent-bridge/bin/Watch-Bridge.ps1'
        $hashProperty = $staleDeployment.files.PSObject.Properties[$staleRelative]
        if (
            [int]$staleDeployment.schema_version -ne 1 -or
            [string]$staleDeployment.source_commit -cne $staleGeneration -or
            (Get-FileHash `
                -LiteralPath $staleDeploymentPath `
                -Algorithm SHA256).Hash -cne $staleDeploymentSnapshot.Hash -or
            $null -eq $hashProperty -or
            [string]$hashProperty.Value -cnotmatch '^[0-9A-Fa-f]{64}$' -or
            (Get-FileHash -LiteralPath $staleScriptFull -Algorithm SHA256).Hash -cne
                ([string]$hashProperty.Value).ToUpperInvariant()
        ) {
            return $false
        }
        $sourceTopLevel = Invoke-WdSupervisorGitCapture `
            -RepositoryRoot $sourceRepositoryFull `
            -Arguments @('rev-parse', '--show-toplevel') `
            -GitExecutable $GitExecutable
        $resolvedGeneration = Invoke-WdSupervisorGitCapture `
            -RepositoryRoot $sourceRepositoryFull `
            -Arguments @('rev-parse', '--verify', "$staleGeneration^{commit}") `
            -GitExecutable $GitExecutable
        $expectedBlob = Invoke-WdSupervisorGitCapture `
            -RepositoryRoot $sourceRepositoryFull `
            -Arguments @(
                'rev-parse',
                '--verify',
                "${staleGeneration}:.agent-bridge/bin/Watch-Bridge.ps1"
            ) `
            -GitExecutable $GitExecutable
        $actualBlob = Get-WdCanonicalTextGitBlobId -Path $staleScriptFull
        if (
            -not ([IO.Path]::GetFullPath($sourceTopLevel).TrimEnd('\')).Equals(
                $sourceRepositoryFull,
                [StringComparison]::OrdinalIgnoreCase
            ) -or
            $resolvedGeneration -cne $staleGeneration -or
            $expectedBlob -cnotmatch '^[0-9a-f]{40}$' -or
            $actualBlob -cne $expectedBlob
        ) {
            return $false
        }
    }
    catch {
        return $false
    }
    return (
        [string]$arguments[1] -ceq '-NoProfile' -and
        [string]$arguments[2] -ceq '-ExecutionPolicy' -and
        [string]$arguments[3] -ceq 'Bypass' -and
        [string]$arguments[4] -ceq '-File' -and
        [string]$arguments[6] -ceq '-Agent' -and
        [string]$arguments[7] -ceq $Agent -and
        [string]$arguments[8] -ceq '-RuntimeRoot' -and
        ([string]$arguments[9]).Equals(
            $RuntimeRoot,
            [StringComparison]::OrdinalIgnoreCase
        )
    )
}

function Get-WdWatcherReconcileDisposition {
    param(
        [ValidateRange(0, 1000)] [int] $AllCount,
        [ValidateRange(0, 1000)] [int] $ExactCount,
        [ValidateRange(0, 1000)] [int] $ReplaceableCount,
        [bool] $ConflictMarkerExists
    )

    if ($ConflictMarkerExists) { return 'conflict' }
    if ($AllCount -eq 1 -and $ExactCount -eq 1) { return 'current' }
    if ($AllCount -eq 0 -and $ExactCount -eq 0) { return 'launch' }
    if (
        $AllCount -eq 1 -and
        $ExactCount -eq 0 -and
        $ReplaceableCount -eq 1
    ) {
        return 'replace'
    }
    return 'conflict'
}

function Test-WdWatcherPostReconcileState {
    param(
        [ValidateRange(0, 1000)] [int] $AllCount,
        [ValidateRange(0, 1000)] [int] $ExactCount
    )

    return ($AllCount -eq 1 -and $ExactCount -eq 1)
}

function Assert-WdExactWatcherAgentSet {
    param([Parameter(Mandatory)] [string[]] $Agents)

    # Native Lead's hash-pinned session owns its watcher even when this
    # supervisor is OFF. Never add a second producer for that conversation.
    $recognizedRcos = @('claude-rco-1', 'claude-rco-2', 'claude-rco-3')
    # Recognition alone never enrolls a native session. The deployed fleet
    # still provisions four supervised lanes; a fifth needs a separately
    # approved consistent fleet/native registration and watcher configuration.
    $runtimeWatcherAgents = @(
        'codex-tools-1',
        'claude-rco-1',
        'claude-rco-2',
        'fable-5'
    )
    $recognizedWatchers = @('codex-tools-1', 'fable-5') + $recognizedRcos
    if (@($Agents | Where-Object { $_ -cnotin $recognizedWatchers }).Count -ne 0) {
        throw 'supervisor watcher configuration contains an unrecognized identity'
    }
    if ($Agents -ccontains 'claude-rco-3') {
        throw 'claude-rco-3 is recognized but not provisioned as a supervised fleet lane; HOLD'
    }
    if (
        $Agents.Count -ne $runtimeWatcherAgents.Count -or
        @(Compare-Object `
            -ReferenceObject $runtimeWatcherAgents `
            -DifferenceObject $Agents `
            -CaseSensitive).Count -ne 0
    ) {
        throw 'supervisor watcher identities are not the exact four supervised lanes; native Lead owns its producer'
    }
}

function Get-WdRetiredLeadWatcherDisposition {
    param(
        [ValidateRange(0,1000)][int]$AllCount,
        [ValidateRange(0,1000)][int]$ExactCount,
        [ValidateRange(0,1000)][int]$ReplaceableCount,
        [bool]$ConflictMarkerExists,
        [bool]$NewGenerationProducerVerified = $false
    )
    # Never adopt or retire an opaque, duplicate or persistently conflicted
    # process. The caller independently verifies PID, creation time and paths.
    if ($ConflictMarkerExists) { return 'conflict' }
    if ($AllCount -eq 0 -and $ExactCount -eq 0 -and $ReplaceableCount -eq 0) {
        return 'absent'
    }
    if ($AllCount -eq 1 -and ($ExactCount + $ReplaceableCount) -eq 1) {
        # A canary-first install does not relaunch Lead, so this watcher may be
        # its only producer: retire it only once a new-generation native Lead
        # session producer is verified, otherwise keep it.
        if ($NewGenerationProducerVerified) { return 'retire' }
        return 'keep'
    }
    return 'conflict'
}

function Get-WdLeadWatcherPostReconcileResult {
    param(
        [Parameter(Mandatory)][ValidateSet('absent','keep','retire')][string]$Disposition,
        [ValidateRange(0,1000)][int]$RemainingCount
    )
    # A kept watcher must still be the one external producer; a retired or
    # absent one must be gone. Anything else is a conflict, never a success.
    if ($Disposition -ceq 'keep') {
        if ($RemainingCount -eq 1) { return 'kept' }
        return 'conflict'
    }
    if ($RemainingCount -eq 0) { return 'retired' }
    return 'conflict'
}

function Invoke-WdWatcherFleetPlan {
    param(
        [Parameter(Mandatory)]
        [AllowEmptyCollection()]
        [object[]] $Plans,
        [string[]] $ConflictMessages = @(),
        [switch] $Apply,
        [Parameter(Mandatory)] [scriptblock] $PrepareAction,
        [Parameter(Mandatory)] [scriptblock] $ReportAction,
        [Parameter(Mandatory)] [scriptblock] $StopAction,
        [Parameter(Mandatory)] [scriptblock] $LaunchAction
    )

    if ($ConflictMessages.Count -gt 0) { return $false }
    if ($Plans.Count -eq 0) { return $true }
    if ($Apply) {
        $null = & $PrepareAction $Plans
    }
    foreach ($plan in $Plans) {
        $action = [string]$plan.action
        if ($action -notin @('current', 'launch', 'replace', 'retire')) {
            throw "unsupported watcher reconciliation action: $action"
        }
        if ($action -ceq 'current') { continue }
        if (-not $Apply) {
            $null = & $ReportAction $plan
            continue
        }
        if ($action -cin @('replace','retire')) {
            $null = & $StopAction $plan
        }
        if ($action -ceq 'retire') { continue }
        $null = & $LaunchAction $plan
    }
    return $true
}

function ConvertTo-SupervisorUtc {
    param([Parameter(Mandatory)] $Value)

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
    if (-not [DateTimeOffset]::TryParse(
            [string]$Value,
            [Globalization.CultureInfo]::InvariantCulture,
            (
                [Globalization.DateTimeStyles]::AssumeUniversal -bor
                [Globalization.DateTimeStyles]::AdjustToUniversal
            ),
            [ref]$parsed
        )) {
        throw 'invalid Tools timestamp'
    }
    return $parsed.ToUniversalTime()
}

function Test-ToolsConversationNativeProcess {
    param(
        [Parameter(Mandatory)] $OwnerProcess,
        [Parameter(Mandatory)] $Record
    )

    try {
        $nativePidProperty = $Record.PSObject.Properties['native_pid']
        $nativeParentProperty = $Record.PSObject.Properties['native_parent_pid']
        if (
            $null -eq $nativePidProperty -or
            $nativePidProperty.Value -isnot [int] -or
            $null -eq $nativeParentProperty -or
            $nativeParentProperty.Value -isnot [int]
        ) {
            return $false
        }
        $nativePid = [int]$nativePidProperty.Value
        $ownerPid = [int]$OwnerProcess.ProcessId
        if (
            $nativePid -le 0 -or
            $nativePid -eq $ownerPid -or
            [int]$nativeParentProperty.Value -ne $ownerPid
        ) {
            return $false
        }
        $nativeMatches = @(
            Get-CimInstance `
                -ClassName Win32_Process `
                -ErrorAction Stop | Where-Object { [int]$_.ProcessId -eq $nativePid }
        )
        if ($nativeMatches.Count -ne 1) { return $false }
        $native = $nativeMatches[0]
        $expectedExecutable = [IO.Path]::GetFullPath(
            [string]$Record.codex_command
        )
        $actualExecutable = [IO.Path]::GetFullPath(
            [string]$native.ExecutablePath
        )
        if (
            [int]$native.ParentProcessId -ne $ownerPid -or
            [string]$native.Name -cne 'codex.exe' -or
            -not $actualExecutable.Equals(
                $expectedExecutable,
                [StringComparison]::OrdinalIgnoreCase
            )
        ) {
            return $false
        }
        $ownerStarted = ConvertTo-SupervisorUtc $OwnerProcess.CreationDate
        $nativeStarted = ConvertTo-SupervisorUtc $native.CreationDate
        $recordedNativeStarted = ConvertTo-SupervisorUtc `
            $Record.native_process_start_utc
        return (
            $nativeStarted -ge $ownerStarted.AddSeconds(-1) -and
            [Math]::Abs((
                    $recordedNativeStarted - $nativeStarted
                ).TotalSeconds) -le 1
        )
    }
    catch {
        return $false
    }
}

function Test-ToolsWrapperReadiness {
    param(
        [Parameter(Mandatory)] $Process,
        [Parameter(Mandatory)] $Tools,
        [Parameter(Mandatory)] $Validation,
        [Parameter(Mandatory)] [string] $Generation,
        [Parameter(Mandatory)] [string] $ConfigPath,
        [Parameter(Mandatory)] [string] $ReadinessPath
    )

    try {
        if (-not (Test-Path -LiteralPath $ReadinessPath -PathType Leaf)) {
            return $false
        }
        $record = Get-Content -LiteralPath $ReadinessPath -Raw -Encoding UTF8 |
            ConvertFrom-Json -ErrorAction Stop
        $surfaceProperty = $Tools.PSObject.Properties['conversation_surface']
        $conversationSurface = if ($null -eq $surfaceProperty) {
            'none'
        } else {
            [string]$surfaceProperty.Value
        }
        if ($conversationSurface -cnotin @('none', 'local_window', 'native_terminal')) {
            return $false
        }
        $expectedSchema = if ($conversationSurface -ceq 'native_terminal') { 'wd.tools-consumer-ready.v3' } elseif ($conversationSurface -ceq 'local_window') {
            'wd.tools-consumer-ready.v2'
        } else {
            'wd.tools-consumer-ready.v1'
        }
        $expectedCodex = [IO.Path]::GetFullPath(
            [string]$Validation.codex_command
        )
        $expectedPython = [IO.Path]::GetFullPath(
            [string]$Validation.python_executable
        )
        $expectedCodexHash = [string]$Validation.codex_command_sha256
        $expectedPythonHash = [string]$Validation.python_executable_sha256
        if (
            $expectedCodexHash -cnotmatch '^[0-9A-F]{64}$' -or
            $expectedPythonHash -cnotmatch '^[0-9A-F]{64}$' -or
            (Get-FileHash -LiteralPath $expectedCodex -Algorithm SHA256).Hash -cne
                $expectedCodexHash -or
            (Get-FileHash -LiteralPath $expectedPython -Algorithm SHA256).Hash -cne
                $expectedPythonHash
        ) {
            return $false
        }
        $resumeCurrent = [string]$Tools.resume_policy -ceq 'current_worktree'
        $pinValid = if ($resumeCurrent) {
            [string]$record.branch -cmatch '^\S+$' -and
            [string]$record.head -cmatch '^[0-9a-f]{40}$' -and
            [string]$record.baseline_branch -ceq [string]$Tools.expected_branch -and
            [string]$record.baseline_head -ceq [string]$Tools.expected_head
        }
        else {
            [string]$record.branch -ceq [string]$Tools.expected_branch -and
            [string]$record.head -ceq [string]$Tools.expected_head
        }
        if (
            [string]$record.schema -cne $expectedSchema -or
            [string]$record.generation -cne $Generation -or
            [int]$record.pid -ne [int]$Process.ProcessId -or
            -not $pinValid -or
            [string]$record.resume_policy -cne [string]$Tools.resume_policy -or
            [string]$record.model -cne [string]$Tools.model -or
            [string]$record.reasoning_effort -cne [string]$Tools.reasoning_effort -or
            -not ([string]$record.codex_command).Equals(
                $expectedCodex,
                [StringComparison]::OrdinalIgnoreCase
            ) -or
            [string]$record.codex_command_sha256 -cne $expectedCodexHash -or
            -not ([string]$record.python_executable).Equals(
                $expectedPython,
                [StringComparison]::OrdinalIgnoreCase
            ) -or
            [string]$record.python_executable_sha256 -cne $expectedPythonHash -or
            -not (Test-WdSupervisorJsonBooleanTrue `
                -Object $record `
                -Name 'target_state_manifested') -or
            [string]$record.run_id -cnotmatch '^[A-Za-z0-9._-]{1,128}$' -or
            [string]$record.session_id -cne [string]$record.run_id -or
            -not (Test-WdSupervisorJsonBooleanTrue `
                -Object $record `
                -Name 'append_canary') -or
            [string]$record.append_canary_task_id -cne
                "wd-append-canary-$([string]$record.run_id)" -or
            -not (Test-WdSupervisorJsonIntegerRange `
                -Object $record `
                -Name 'append_canary_latency_ms' `
                -Minimum 0 `
                -Maximum 5000) -or
            [string]$record.target_state_id -cne 'wd-swarm-target-state-v1' -or
            -not ([string]$record.config_path).Equals(
                $ConfigPath,
                [StringComparison]::OrdinalIgnoreCase
            ) -or
            -not ([string]$record.worktree).Equals(
                [string]$Tools.worktree,
                [StringComparison]::OrdinalIgnoreCase
            )
        ) {
            return $false
        }
        $processCreated = ConvertTo-SupervisorUtc $Process.CreationDate
        $recordCreated = ConvertTo-SupervisorUtc $record.process_start_utc
        $readyAt = ConvertTo-SupervisorUtc $record.ready_at_utc
        $canaryAt = ConvertTo-SupervisorUtc $record.append_canary_event_utc
        $commonTimestampsValid = (
            [Math]::Abs(($recordCreated - $processCreated).TotalSeconds) -le 1 -and
            $readyAt -ge $recordCreated -and
            $canaryAt -ge $recordCreated.AddSeconds(-5) -and
            $canaryAt -le $readyAt
        )
        if (-not $commonTimestampsValid) { return $false }
        if ($conversationSurface -ceq 'none') {
            return $true
        }
        if ($conversationSurface -ceq 'native_terminal') {
            if ($record.status -cne 'terminal_ready' -or $record.readiness_scope -cne 'native_cli_only' -or
                $record.conversation_surface -cne 'native_terminal' -or $record.agent -cne 'codex-tools-1' -or
                $record.task_completion_verified -isnot [bool] -or $record.task_completion_verified -or
                [string]$record.thread_id -cnotmatch '^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$') { return $false }
            return (Test-ToolsConversationNativeProcess -OwnerProcess $Process -Record $record)
        }

        $pidProperty = $record.PSObject.Properties['pid']
        $transportProperty = $record.PSObject.Properties['transport_ready']
        $checkpointProperty = $record.PSObject.Properties[
            'native_checkpoint_verified'
        ]
        $taskCompletionProperty = $record.PSObject.Properties[
            'task_completion_verified'
        ]
        $networkProperty = $record.PSObject.Properties[
            'conversation_network_access'
        ]
        $validationNetworkProperty = $Validation.PSObject.Properties[
            'conversation_network_access'
        ]
        if (
            $null -eq $pidProperty -or
            $pidProperty.Value -isnot [int] -or
            $null -eq $transportProperty -or
            $transportProperty.Value -isnot [bool] -or
            -not [bool]$transportProperty.Value -or
            $null -eq $checkpointProperty -or
            $checkpointProperty.Value -isnot [bool] -or
            $null -eq $taskCompletionProperty -or
            $taskCompletionProperty.Value -isnot [bool] -or
            [bool]$taskCompletionProperty.Value -or
            $null -eq $networkProperty -or
            $networkProperty.Value -isnot [bool] -or
            $null -eq $validationNetworkProperty -or
            $validationNetworkProperty.Value -isnot [bool] -or
            [bool]$networkProperty.Value -ne
                [bool]$validationNetworkProperty.Value -or
            [string]$record.status -cne 'transport_ready' -or
            [string]$record.readiness_scope -cne 'ui_transport_only' -or
            [string]$record.conversation_surface -cne 'local_window' -or
            [string]$record.agent -cne [string]$Tools.agent -or
            [string]$record.thread_id -cnotmatch '^[A-Za-z0-9._:-]{1,256}$' -or
            [string]$record.transport_ready_at_utc -cne
                [string]$record.ready_at_utc
        ) {
            return $false
        }
        $recordRoots = @($record.conversation_additional_writable_roots)
        $validationRoots = @(
            $Validation.conversation_additional_writable_roots
        )
        if (
            $recordRoots.Count -ne $validationRoots.Count -or
            @(Compare-Object `
                -ReferenceObject $validationRoots `
                -DifferenceObject $recordRoots `
                -CaseSensitive).Count -ne 0
        ) {
            return $false
        }
        foreach ($conversationCodeName in @(
                'Invoke-WdLaneTurnLoop.ps1',
                'Show-WdOperatorConversation.ps1',
                'Invoke-WdCodexConversationLoop.ps1'
            )) {
            $recordHash = $record.conversation_code_sha256.PSObject.Properties[
                $conversationCodeName
            ]
            $validationHash = $Validation.conversation_code_sha256.PSObject.Properties[
                $conversationCodeName
            ]
            if (
                $null -eq $recordHash -or
                $null -eq $validationHash -or
                [string]$recordHash.Value -cnotmatch '^[0-9A-F]{64}$' -or
                [string]$recordHash.Value -cne [string]$validationHash.Value
            ) {
                return $false
            }
        }
        $transportAt = ConvertTo-SupervisorUtc $record.transport_ready_at_utc
        $nativeStarted = ConvertTo-SupervisorUtc `
            $record.native_process_start_utc
        if (
            $transportAt -lt $recordCreated -or
            $nativeStarted -lt $recordCreated.AddSeconds(-1) -or
            $nativeStarted -gt $transportAt -or
            -not (Test-ToolsConversationNativeProcess `
                -OwnerProcess $Process `
                -Record $record)
        ) {
            return $false
        }

        $lastTurnAtText = [string]$record.last_turn_finalized_at_utc
        $lastCheckpointAtText = [string]$record.last_checkpoint_verified_at_utc
        if ([string]::IsNullOrWhiteSpace($lastTurnAtText)) {
            if (
                [bool]$checkpointProperty.Value -or
                -not [string]::IsNullOrWhiteSpace([string]$record.last_turn_id) -or
                -not [string]::IsNullOrWhiteSpace(
                    [string]$record.last_native_turn_id
                ) -or
                -not [string]::IsNullOrWhiteSpace(
                    [string]$record.last_native_status
                ) -or
                -not [string]::IsNullOrWhiteSpace(
                    [string]$record.last_turn_disposition
                )
            ) {
                return $false
            }
        }
        else {
            $lastTurnAt = ConvertTo-SupervisorUtc $lastTurnAtText
            if (
                $lastTurnAt -lt $transportAt -or
                $lastTurnAt -gt [DateTimeOffset]::UtcNow.AddSeconds(5) -or
                [string]$record.last_turn_id -cnotmatch
                    '^turn-[0-9a-f]{32}$' -or
                [string]$record.last_native_turn_id -cnotmatch
                    '^[A-Za-z0-9._:-]{1,256}$' -or
                [string]$record.last_native_status -cnotmatch
                    '^[A-Za-z][A-Za-z0-9._:-]{0,63}$' -or
                [string]::IsNullOrWhiteSpace(
                    [string]$record.last_turn_disposition
                ) -or
                ([string]$record.last_turn_disposition).Length -gt 1024 -or
                ([string]$record.last_turn_disposition).IndexOfAny(
                    [char[]]@("`r", "`n", [char]0)
                ) -ge 0
            ) {
                return $false
            }
            if (
                [bool]$checkpointProperty.Value -and
                (
                    [string]$record.last_native_status -cne 'completed' -or
                    [string]$record.last_turn_disposition -cnotin
                        @('completed', 'blocked', 'idle')
                )
            ) {
                return $false
            }
        }
        if ([string]::IsNullOrWhiteSpace($lastCheckpointAtText)) {
            if (
                [bool]$checkpointProperty.Value -or
                -not [string]::IsNullOrWhiteSpace(
                    [string]$record.last_checkpoint_turn_id
                ) -or
                -not [string]::IsNullOrWhiteSpace(
                    [string]$record.last_checkpoint_native_turn_id
                ) -or
                -not [string]::IsNullOrWhiteSpace(
                    [string]$record.last_checkpoint_disposition
                )
            ) {
                return $false
            }
        }
        else {
            $lastCheckpointAt = ConvertTo-SupervisorUtc $lastCheckpointAtText
            if (
                [string]::IsNullOrWhiteSpace($lastTurnAtText) -or
                $lastCheckpointAt -lt $transportAt -or
                $lastCheckpointAt -gt $lastTurnAt -or
                $lastCheckpointAt -gt [DateTimeOffset]::UtcNow.AddSeconds(5) -or
                [string]$record.last_checkpoint_turn_id -cnotmatch
                    '^turn-[0-9a-f]{32}$' -or
                [string]$record.last_checkpoint_native_turn_id -cnotmatch
                    '^[A-Za-z0-9._:-]{1,256}$' -or
                [string]$record.last_checkpoint_disposition -cnotin
                    @('completed', 'blocked', 'idle')
            ) {
                return $false
            }
            if (
                [bool]$checkpointProperty.Value -and
                (
                    [string]$record.last_checkpoint_turn_id -cne
                        [string]$record.last_turn_id -or
                    [string]$record.last_checkpoint_native_turn_id -cne
                        [string]$record.last_native_turn_id -or
                    [string]$record.last_checkpoint_disposition -cne
                        [string]$record.last_turn_disposition -or
                    [Math]::Abs(($lastCheckpointAt - $lastTurnAt).TotalSeconds) -gt 1
                )
            ) {
                return $false
            }
        }
        return $true
    }
    catch {
        return $false
    }
}

function Test-ToolsReadinessTargetsProcess {
    param(
        [Parameter(Mandatory)] $Process,
        [Parameter(Mandatory)] [string] $Generation,
        [Parameter(Mandatory)] [string] $ReadinessPath
    )

    try {
        if (-not (Test-Path -LiteralPath $ReadinessPath -PathType Leaf)) {
            return $false
        }
        $record = Get-Content -LiteralPath $ReadinessPath -Raw -Encoding UTF8 |
            ConvertFrom-Json -ErrorAction Stop
        # A PID alone can be reused: the record must also name this process's
        # start time, with the same 2 s tolerance as Test-ToolsReadinessOwnerGone.
        # A missing or unreadable time on either side throws and proves nothing.
        if ([int]$record.pid -ne [int]$Process.ProcessId -or
            [string]$record.generation -cne $Generation) {
            return $false
        }
        $recordedStart = ConvertTo-SupervisorUtc $record.process_start_utc
        $processStart = ConvertTo-SupervisorUtc $Process.CreationDate
        return [Math]::Abs(($processStart - $recordedStart).TotalSeconds) -le 2
    }
    catch {
        return $false
    }
}

function Test-ToolsReadinessOwnerGone {
    # True only when the readiness record names a wrapper that is provably no
    # longer running: its PID is absent, or the PID was reused by a process with
    # a different creation time. A missing or unreadable record proves nothing.
    param(
        [Parameter(Mandatory)] [AllowEmptyCollection()] [object[]] $Processes,
        [Parameter(Mandatory)] [string] $ReadinessPath
    )

    try {
        if (-not (Test-Path -LiteralPath $ReadinessPath -PathType Leaf)) {
            return $false
        }
        $record = Get-Content -LiteralPath $ReadinessPath -Raw -Encoding UTF8 |
            ConvertFrom-Json -ErrorAction Stop
        $recordedPid = [int]$record.pid
        if ($recordedPid -le 0) { return $false }
        $recordedStart = ConvertTo-SupervisorUtc $record.process_start_utc
        $live = @($Processes | Where-Object { [int]$_.ProcessId -eq $recordedPid })
        if ($live.Count -eq 0) { return $true }
        if ($live.Count -ne 1) { return $false }
        $liveStart = ConvertTo-SupervisorUtc $live[0].CreationDate
        return [Math]::Abs(($liveStart - $recordedStart).TotalSeconds) -gt 2
    }
    catch {
        return $false
    }
}

function Test-ToolsWrapperWithinStartupGrace {
    param(
        [Parameter(Mandatory)] $Process,
        [Parameter(Mandatory)] [int] $GraceSeconds
    )

    try {
        $age = [DateTimeOffset]::UtcNow - (
            ConvertTo-SupervisorUtc $Process.CreationDate
        )
        return $age.TotalSeconds -ge -5 -and $age.TotalSeconds -le $GraceSeconds
    }
    catch {
        return $false
    }
}

function Get-AgentCommandProcesses {
    param(
        [Parameter(Mandatory)] [object[]] $Processes,
        [Parameter(Mandatory)] [string] $ScriptName,
        [Parameter(Mandatory)] [string] $Agent
    )

    return @(
        $Processes |
            Where-Object {
                $hostKind = if ([string]$_.Name -ieq 'powershell.exe') {
                    'WindowsPowerShell'
                } elseif ([string]$_.Name -ieq 'pwsh.exe') {
                    'Pwsh'
                } else {
                    ''
                }
                $hostKind -and
                (Test-NamedCommandLineLeafArgument `
                    -CommandLine ([string]$_.CommandLine) `
                    -HostKind $hostKind `
                    -Name 'File' `
                    -Leaf $ScriptName) -and
                (Test-WdWatcherScriptArgument `
                    -CommandLine ([string]$_.CommandLine) `
                    -HostKind $hostKind `
                    -Name 'Agent' `
                    -Value $Agent)
            }
    )
}

function Invoke-WithChildIdentity {
    param(
        [Parameter(Mandatory)] [string] $Agent,
        [Parameter(Mandatory)] [string] $RuntimeRoot,
        [Parameter(Mandatory)] [scriptblock] $Action
    )

    $values = @{}
    $names = @(
        'AGENT_BRIDGE_RUNTIME_ROOT',
        'AGENT_BRIDGE_AGENT',
        'AGENT_BRIDGE_RUN_ID',
        'AGENT_BRIDGE_SESSION_ID',
        'AGENT_BRIDGE_AGENT_UUID',
        'AGENT_BRIDGE_ROLE',
        'AGENT_BRIDGE_CAPABILITIES',
        'AGENT_BRIDGE_OWNER_SESSION_ID',
        'AGENT_BRIDGE_OWNER_TOKEN',
        'AGENT_BRIDGE_OWNER_PID',
        'AGENT_BRIDGE_OWNER_PROCESS_START_UTC'
    )
    foreach ($name in $names) {
        $values[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }

    try {
        foreach ($name in $names) {
            [Environment]::SetEnvironmentVariable($name, $null, 'Process')
        }
        [Environment]::SetEnvironmentVariable(
            'AGENT_BRIDGE_RUNTIME_ROOT',
            $RuntimeRoot,
            'Process'
        )
        [Environment]::SetEnvironmentVariable('AGENT_BRIDGE_AGENT', $Agent, 'Process')
        & $Action
    }
    finally {
        foreach ($name in $names) {
            [Environment]::SetEnvironmentVariable($name, $values[$name], 'Process')
        }
    }
}

function ConvertTo-WindowsCommandLineArgument {
    param(
        [Parameter(Mandatory)]
        [AllowEmptyString()]
        [string] $Value
    )

    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') {
        return $Value
    }

    # Win32_Process.Create accepts one native command-line string. Quote each
    # argv element with the CommandLineToArgvW backslash/quote rules so paths
    # containing whitespace or literal quotes cannot change argument shape.
    $builder = New-Object Text.StringBuilder
    [void]$builder.Append('"')
    $backslashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq '\') {
            $backslashes += 1
            continue
        }
        if ($character -eq '"') {
            if ($backslashes -gt 0) {
                [void]$builder.Append(('\' * ($backslashes * 2)))
            }
            [void]$builder.Append('\"')
            $backslashes = 0
            continue
        }
        if ($backslashes -gt 0) {
            [void]$builder.Append(('\' * $backslashes))
            $backslashes = 0
        }
        [void]$builder.Append($character)
    }
    if ($backslashes -gt 0) {
        [void]$builder.Append(('\' * ($backslashes * 2)))
    }
    [void]$builder.Append('"')
    return $builder.ToString()
}

function Start-OutOfTaskJobPowerShell {
    param(
        [Parameter(Mandatory)] [string] $HostPath,
        [Parameter(Mandatory)] [string[]] $ArgumentList,
        [Parameter(Mandatory)] [string] $Name,
        [switch] $VisibleTerminal,
        [hashtable] $EnvironmentOverrides = @{}
    )

    # A direct Start-Process child remains in Task Scheduler's job and can be
    # terminated as soon as this short supervisor action exits. WMI creates the
    # long-lived headless consumer outside that job while retaining the same
    # interactive user token and session.
    if ($VisibleTerminal) {
        $terminal = @(Get-Command wt.exe -CommandType Application -ErrorAction Stop)[0].Source
        $terminalArguments = @('-w','new','new-tab','--title','codex-tools-1', $HostPath) + $ArgumentList
        $terminalLine = @($terminalArguments | ForEach-Object { ConvertTo-WindowsCommandLineArgument $_ }) -join ' '
        # WMI cannot activate the WindowsApps wt.exe execution alias directly.
        # A short native PowerShell process outside the scheduler job activates
        # Terminal. Encode a script made only from single-quoted literals; no
        # prompt text, path or argument is interpreted as PowerShell code.
        $bootstrap = "Start-Process -WindowStyle Normal -FilePath '" + $terminal.Replace("'", "''") +
            "' -ArgumentList '" + $terminalLine.Replace("'", "''") + "'"
        $ArgumentList = @('-NoLogo','-NoProfile','-NonInteractive','-EncodedCommand',
            [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($bootstrap)))
    }
    $commandParts = New-Object 'System.Collections.Generic.List[string]'
    $commandParts.Add((ConvertTo-WindowsCommandLineArgument $HostPath))
    foreach ($argument in $ArgumentList) {
        $commandParts.Add((ConvertTo-WindowsCommandLineArgument $argument))
    }
    $commandLine = $commandParts -join ' '
    $environment = New-Object 'System.Collections.Generic.List[string]'
    $processEnvironment = [Environment]::GetEnvironmentVariables('Process')
    foreach ($name in $EnvironmentOverrides.Keys) {
        $processEnvironment[$name] = $EnvironmentOverrides[$name]
    }
    foreach ($environmentKey in @($processEnvironment.Keys | Sort-Object)) {
        $environmentName = [string]$environmentKey
        $environmentValue = [string]$processEnvironment[$environmentKey]
        if (
            $environmentName.IndexOf([char]0) -ge 0 -or
            $environmentName.IndexOf('=') -ge 0 -or
            $environmentValue.IndexOf([char]0) -ge 0
        ) {
            throw "cannot forward invalid process environment entry '$environmentName'"
        }
        $environment.Add("${environmentName}=${environmentValue}")
    }
    $startup = New-CimInstance `
        -ClassName Win32_ProcessStartup `
        -Property @{
            CreateFlags = [uint32](
                0x08000000 -bor  # CREATE_NO_WINDOW
                0x00000400       # CREATE_UNICODE_ENVIRONMENT
            )
            ShowWindow = [uint16]0
            EnvironmentVariables = [string[]]$environment.ToArray()
        } `
        -ClientOnly `
        -ErrorAction Stop
    $created = Invoke-CimMethod `
        -ClassName Win32_Process `
        -MethodName Create `
        -Arguments @{
            CommandLine = $commandLine
            ProcessStartupInformation = $startup
        } `
        -ErrorAction Stop
    if (
        [int]$created.ReturnValue -ne 0 -or
        [int]$created.ProcessId -le 0
    ) {
        throw (
            "out-of-task-job launch failed for ${Name}: " +
            "return_value=$($created.ReturnValue) pid=$($created.ProcessId)"
        )
    }
    $actions.Add(
        "RELAUNCHED $Name pid=$([int]$created.ProcessId) out-of-task-job"
    )
}

function New-WdWatcherReplacementMarker {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $Agent,
        [Parameter(Mandatory)] $StaleProcess,
        [Parameter(Mandatory)] [string] $StaleGeneration,
        [Parameter(Mandatory)] [string] $TargetGeneration
    )

    $markerFull = [IO.Path]::GetFullPath($Path)
    $parent = Split-Path -Parent $markerFull
    $parentParent = Split-Path -Parent $parent
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $parentParent -ExpectedType Directory)
    if (-not (Test-Path -LiteralPath $parent)) {
        [void](New-Item `
            -ItemType Directory `
            -Path $parent `
            -ErrorAction Stop)
    }
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $parent -ExpectedType Directory)
    if (Test-Path -LiteralPath $markerFull) {
        throw "watcher replacement marker already exists: $markerFull"
    }
    $record = [ordered]@{
        schema = 'wd.watcher-replacement-in-progress.v1'
        created_at_utc = [DateTime]::UtcNow.ToString('o')
        supervisor_pid = $PID
        agent = $Agent
        stale_generation = $StaleGeneration
        target_generation = $TargetGeneration
        stale_pid = [int]$StaleProcess.ProcessId
        stale_creation_date = [string]$StaleProcess.CreationDate
    }
    $json = ($record | ConvertTo-Json -Depth 4 -Compress) + "`n"
    $stream = [IO.File]::Open(
        $markerFull,
        [IO.FileMode]::CreateNew,
        [IO.FileAccess]::Write,
        [IO.FileShare]::None
    )
    try {
        $writer = [IO.StreamWriter]::new(
            $stream,
            [Text.UTF8Encoding]::new($false)
        )
        try {
            $writer.Write($json)
            $writer.Flush()
            $stream.Flush($true)
        }
        finally {
            $writer.Dispose()
        }
    }
    finally {
        $stream.Dispose()
    }
}

function Remove-WdWatcherReplacementMarker {
    param([Parameter(Mandatory)] [string] $Path)

    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $Path -ExpectedType Leaf)
    Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
}

function Write-ToolsReplacementConflict {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [int] $RootPid,
        [Parameter(Mandatory)] [string] $Reason,
        [int[]] $ProcessIds = @()
    )

    if (Test-Path -LiteralPath $Path) {
        # Watcher replacement pre-creates a stronger identity/generation marker
        # before any stop. Never overwrite that durable fail-closed evidence.
        return
    }
    $parent = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $parent -PathType Container)) {
        [void](New-Item -ItemType Directory -Path $parent -Force -ErrorAction Stop)
    }
    $temporary = "$Path.$PID.tmp"
    $record = [ordered]@{
        schema = 'wd.tools-replacement-conflict.v1'
        created_at_utc = [DateTime]::UtcNow.ToString('o')
        supervisor_pid = $PID
        stale_root_pid = $RootPid
        process_ids = @($ProcessIds | Sort-Object -Unique)
        reason = $Reason
    }
    try {
        $record |
            ConvertTo-Json -Depth 4 |
            Set-Content -LiteralPath $temporary -Encoding UTF8
        Move-Item -LiteralPath $temporary -Destination $Path -Force
    }
    finally {
        if (Test-Path -LiteralPath $temporary -PathType Leaf) {
            Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue
        }
    }
}

function Throw-ToolsReplacementConflict {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [int] $RootPid,
        [Parameter(Mandatory)] [string] $Reason,
        [int[]] $ProcessIds = @()
    )

    try {
        Write-ToolsReplacementConflict `
            -Path $Path `
            -RootPid $RootPid `
            -Reason $Reason `
            -ProcessIds $ProcessIds
    }
    catch {
        throw (
            "$Reason; additionally failed to persist Tools replacement conflict " +
            "marker '$Path': $($_.Exception.Message)"
        )
    }
    throw "$Reason; persistent replacement conflict recorded at '$Path'"
}

function Test-ToolsLineageEdge {
    param(
        [Parameter(Mandatory)] $ParentProcess,
        [Parameter(Mandatory)] $ChildProcess
    )

    if (
        [int]$ChildProcess.ProcessId -eq [int]$ParentProcess.ProcessId -or
        [int]$ChildProcess.ParentProcessId -ne [int]$ParentProcess.ProcessId
    ) {
        return $false
    }
    $parentCreated = (
        [DateTime]$ParentProcess.CreationDate
    ).ToUniversalTime()
    $childCreated = (
        [DateTime]$ChildProcess.CreationDate
    ).ToUniversalTime()
    return $childCreated.Ticks -ge $parentCreated.Ticks
}

function Stop-VerifiedProcessTree {
    param(
        [Parameter(Mandatory)] $RootProcess,
        [Parameter(Mandatory)] [object[]] $InitialProcesses,
        [Parameter(Mandatory)] [string] $ConflictPath
    )

    $rootPid = [int]$RootProcess.ProcessId
    $initialTree = @($RootProcess)
    $initialLineage = @{ $rootPid = $RootProcess }
    do {
        $added = $false
        foreach ($candidate in $InitialProcesses) {
            $candidatePid = [int]$candidate.ProcessId
            $parentPid = [int]$candidate.ParentProcessId
            if (
                -not $initialLineage.ContainsKey($candidatePid) -and
                $initialLineage.ContainsKey($parentPid) -and
                (Test-ToolsLineageEdge `
                    -ParentProcess $initialLineage[$parentPid] `
                    -ChildProcess $candidate)
            ) {
                $initialLineage[$candidatePid] = $candidate
                $initialTree += $candidate
                $added = $true
            }
        }
    } while ($added)
    $lineageByPid = @{}
    foreach ($process in $initialTree) {
        $lineageByPid[[int]$process.ProcessId] = $process
    }

    $taskkill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
    if (-not (Test-Path -LiteralPath $taskkill -PathType Leaf)) {
        Throw-ToolsReplacementConflict `
            -Path $ConflictPath `
            -RootPid $rootPid `
            -Reason "taskkill is missing: $taskkill" `
            -ProcessIds @($lineageByPid.Keys)
    }

    $deadline = (Get-Date).AddSeconds(5)
    $clearSamples = 0
    $rootKillSucceeded = $false
    $lastActiveIds = @()
    do {
        $currentProcesses = @(Get-CimInstance Win32_Process -ErrorAction Stop)
        $currentRoot = @(
            $currentProcesses |
                Where-Object { [int]$_.ProcessId -eq $rootPid }
        )
        if ($currentRoot.Count -gt 1) {
            Throw-ToolsReplacementConflict `
                -Path $ConflictPath `
                -RootPid $rootPid `
                -Reason "multiple current processes reported stale Tools PID $rootPid" `
                -ProcessIds @($rootPid)
        }
        if (-not $rootKillSucceeded -and $currentRoot.Count -eq 0) {
            Throw-ToolsReplacementConflict `
                -Path $ConflictPath `
                -RootPid $rootPid `
                -Reason (
                    'stale Tools wrapper exited before its process tree could be ' +
                    "re-attested and stopped: $rootPid"
                ) `
                -ProcessIds @($lineageByPid.Keys)
        }

        # Persist every observed lineage identity across samples. This still
        # finds a grandchild after its parent has exited and closes the common
        # wrapper-exit/orphan race before a replacement can launch.
        $currentTree = @()
        foreach ($candidate in $currentProcesses) {
            $candidatePid = [int]$candidate.ProcessId
            if (-not $lineageByPid.ContainsKey($candidatePid)) {
                continue
            }
            $expected = $lineageByPid[$candidatePid]
            $expectedCreated = (
                [DateTime]$expected.CreationDate
            ).ToUniversalTime()
            $candidateCreated = (
                [DateTime]$candidate.CreationDate
            ).ToUniversalTime()
            if ($candidateCreated.Ticks -ne $expectedCreated.Ticks) {
                Throw-ToolsReplacementConflict `
                    -Path $ConflictPath `
                    -RootPid $rootPid `
                    -Reason (
                        "stale Tools lineage PID identity changed: $candidatePid"
                    ) `
                    -ProcessIds @($candidatePid)
            }
            if (
                $candidatePid -eq $rootPid -and
                (
                    [string]$candidate.Name -cne [string]$RootProcess.Name -or
                    [string]$candidate.CommandLine -cne
                        [string]$RootProcess.CommandLine
                )
            ) {
                Throw-ToolsReplacementConflict `
                    -Path $ConflictPath `
                    -RootPid $rootPid `
                    -Reason (
                        "stale Tools PID identity changed before tree replacement: " +
                        $rootPid
                    ) `
                    -ProcessIds @($rootPid)
            }
            $currentTree += $candidate
        }
        do {
            $added = $false
            foreach ($candidate in $currentProcesses) {
                $candidatePid = [int]$candidate.ProcessId
                $parentPid = [int]$candidate.ParentProcessId
                if (
                    -not $lineageByPid.ContainsKey($candidatePid) -and
                    $lineageByPid.ContainsKey($parentPid) -and
                    (Test-ToolsLineageEdge `
                        -ParentProcess $lineageByPid[$parentPid] `
                        -ChildProcess $candidate)
                ) {
                    $lineageByPid[$candidatePid] = $candidate
                    $currentTree += $candidate
                    $added = $true
                }
            }
        } while ($added)

        $lastActiveIds = @(
            $currentTree | ForEach-Object { [int]$_.ProcessId }
        )
        if ($lastActiveIds.Count -eq 0) {
            if (-not $rootKillSucceeded) {
                Throw-ToolsReplacementConflict `
                    -Path $ConflictPath `
                    -RootPid $rootPid `
                    -Reason 'stale Tools tree cleared without a verified root-tree stop' `
                    -ProcessIds @($lineageByPid.Keys)
            }
            $clearSamples++
            if ($clearSamples -ge 2) {
                return $initialTree.Count
            }
            Start-Sleep -Milliseconds 150
            continue
        }
        $clearSamples = 0

        # Never use taskkill /T here: Windows builds that tree from untrusted
        # live ParentProcessId values and could include a PID-reuse bystander.
        # Stop only lineage members whose creation identity is re-attested
        # immediately before the individual kill.
        $killTargets = @(
            $currentTree |
                Sort-Object {
                    ([DateTime]$_.CreationDate).ToUniversalTime()
                } -Descending
        )
        foreach ($killTarget in $killTargets) {
            $killPid = [int]$killTarget.ProcessId
            $reattested = Get-CimInstance `
                -ClassName Win32_Process `
                -Filter "ProcessId=$killPid" `
                -ErrorAction SilentlyContinue
            if ($null -eq $reattested) {
                continue
            }
            $expectedCreated = (
                [DateTime]$killTarget.CreationDate
            ).ToUniversalTime()
            $reattestedCreated = (
                [DateTime]$reattested.CreationDate
            ).ToUniversalTime()
            if ($reattestedCreated.Ticks -ne $expectedCreated.Ticks) {
                Throw-ToolsReplacementConflict `
                    -Path $ConflictPath `
                    -RootPid $rootPid `
                    -Reason (
                        "stale Tools kill target PID identity changed: $killPid"
                    ) `
                    -ProcessIds @($killPid)
            }
            $previousPreference = $ErrorActionPreference
            try {
                $ErrorActionPreference = 'Continue'
                $killOutput = @(& $taskkill /PID $killPid /F 2>&1)
                $killExit = $LASTEXITCODE
            }
            finally {
                $ErrorActionPreference = $previousPreference
            }
            if ($killExit -ne 0) {
                $afterFailure = Get-CimInstance `
                    -ClassName Win32_Process `
                    -Filter "ProcessId=$killPid" `
                    -ErrorAction SilentlyContinue
                if (
                    $killPid -ne $rootPid -and
                    $null -eq $afterFailure
                ) {
                    continue
                }
                Throw-ToolsReplacementConflict `
                    -Path $ConflictPath `
                    -RootPid $rootPid `
                    -Reason (
                        "taskkill failed for stale Tools lineage PID $killPid " +
                        "with exit $killExit`: $($killOutput -join ' ')"
                    ) `
                    -ProcessIds $lastActiveIds
            }
            if ($killPid -eq $rootPid) {
                $rootKillSucceeded = $true
            }
        }
        Start-Sleep -Milliseconds 200
    } while ((Get-Date) -lt $deadline)

    Throw-ToolsReplacementConflict `
        -Path $ConflictPath `
        -RootPid $rootPid `
        -Reason (
            'stale Tools process tree did not stop before replacement deadline; ' +
            "survivors=$($lastActiveIds -join ',')"
        ) `
        -ProcessIds $lastActiveIds
}

function Test-LegacyDriverProvenNonApply {
    param(
        [Parameter(Mandatory)] $Task,
        [Parameter(Mandatory)] [string] $ExpectedScript
    )

    $taskActions = @($Task.Actions)
    if ($taskActions.Count -eq 0) { return $false }
    $escapedScript = [Regex]::Escape($ExpectedScript)
    $safeArguments = (
        '^(?i:-NoProfile\s+-ExecutionPolicy\s+Bypass\s+-File\s+' +
        '(?:"{0}"|{0})\s+-Loop\s+-PollSeconds\s+120)\s*$'
    ) -f $escapedScript
    $stablePowerShell = Join-Path $env:SystemRoot (
        'System32\WindowsPowerShell\v1.0\powershell.exe'
    )
    foreach ($taskAction in $taskActions) {
        $execute = [string]$taskAction.Execute
        $arguments = [string]$taskAction.Arguments
        if ([string]::IsNullOrWhiteSpace($execute) -or
            [string]::IsNullOrWhiteSpace($arguments)) {
            return $false
        }
        if (
            -not $execute.Equals(
                'powershell.exe',
                [StringComparison]::OrdinalIgnoreCase
            ) -and
            -not $execute.Equals(
                $stablePowerShell,
                [StringComparison]::OrdinalIgnoreCase
            )
        ) {
            return $false
        }
        if ($arguments -notmatch $safeArguments) {
            return $false
        }
    }
    return $true
}

function Get-OptionalScheduledTask {
    param([Parameter(Mandatory)] [string] $TaskName)

    try {
        return Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    }
    catch {
        if (
            [string]$_.FullyQualifiedErrorId -like 'CmdletizationQuery_NotFound*' -or
            $_.CategoryInfo.Category -eq [Management.Automation.ErrorCategory]::ObjectNotFound
        ) {
            return $null
        }
        throw
    }
}

function Invoke-TaskContainment {
    param(
        [Parameter(Mandatory)] [string] $TaskName,
        [Parameter(Mandatory)] [string] $Reason
    )

    $task = Get-OptionalScheduledTask -TaskName $TaskName
    if ($BridgeWorkersOnly) {
        # Supervisor OFF, Bridge workers only: verify the HOLD and never mutate a task. Anything but
        # a visible, disabled, not-running task refuses here, BEFORE any watcher or Tools reconcile.
        if ($null -eq $task) {
            throw "BridgeWorkersOnly: scheduled task '$TaskName' is not observable as this user; the $Reason cannot be proven"
        }
        if ([bool]$task.Settings.Enabled -or [string]$task.State -eq 'Running') {
            throw "BridgeWorkersOnly: scheduled task '$TaskName' is enabled or running; refusing without Disable or Stop ($Reason)"
        }
        $actions.Add("HOLD verified $TaskName disabled/not-running ($Reason)")
        return
    }
    if ($null -eq $task) {
        $actions.Add("WARN scheduled task '$TaskName' not found for $Reason")
        return
    }

    $isRunning = [string]$task.State -eq 'Running'
    $isEnabled = [bool]$task.Settings.Enabled
    if (-not $isRunning -and -not $isEnabled) {
        $actions.Add("HOLD verified $TaskName disabled/not-running ($Reason)")
        return
    }

    if (-not $Apply) {
        if ($isRunning) {
            $actions.Add("WOULD-STOP $TaskName ($Reason)")
        }
        if ($isEnabled) {
            $actions.Add("WOULD-DISABLE $TaskName ($Reason)")
        }
        return
    }

    if ($isEnabled) {
        Disable-ScheduledTask -TaskName $TaskName -ErrorAction Stop | Out-Null
        $actions.Add("DISABLED $TaskName ($Reason)")
    }
    if ($isRunning) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        $actions.Add("STOPPED $TaskName ($Reason)")
    }
    $verifiedTask = Get-OptionalScheduledTask -TaskName $TaskName
    if (
        $null -eq $verifiedTask -or
        [bool]$verifiedTask.Settings.Enabled -or
        [string]$verifiedTask.State -eq 'Running'
    ) {
        throw "scheduled-task HOLD verification failed: $TaskName ($Reason)"
    }
    $actions.Add("HOLD verified $TaskName disabled/not-running ($Reason)")
}

function Invoke-WdReconciliationUnderDriverHold {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [object] $Driver,
        [Parameter(Mandatory)] [scriptblock] $ReconciliationAction
    )

    $standingTaskName = Get-RequiredText $Driver 'standing_task'
    $legacyTaskName = Get-RequiredText $Driver 'legacy_task'
    $legacyScript = [IO.Path]::GetFullPath(
        (Get-RequiredText $Driver 'legacy_script_path')
    )

    # The merge-driver HOLD is the dominant safety boundary.  Complete and
    # verify it before watcher or Tools reconciliation can mutate a process.
    Invoke-TaskContainment $standingTaskName 'deliberate standing-driver HOLD'

    $legacyTask = Get-OptionalScheduledTask -TaskName $legacyTaskName
    if ($BridgeWorkersOnly -and $null -eq $legacyTask) {
        throw "BridgeWorkersOnly: scheduled task '$legacyTaskName' is not observable as this user; legacy verification cannot be proven"
    }
    if ($null -eq $legacyTask) {
        $actions.Add(
            "WARN scheduled task '$legacyTaskName' not found for legacy verification"
        )
    }
    elseif (Test-LegacyDriverProvenNonApply $legacyTask $legacyScript) {
        $actions.Add("LEGACY-NONAPPLY verified $legacyTaskName; left unchanged")
    }
    else {
        Invoke-TaskContainment $legacyTaskName 'legacy action is not proven non-Apply'
    }

    . $ReconciliationAction
}

$configFull = [IO.Path]::GetFullPath($ConfigPath)
[void](Assert-WdSupervisorPathWithoutReparse `
    -Path $PSScriptRoot -ExpectedType Directory)
$sourceRehearsal = -not (Test-Path -LiteralPath (
        Join-Path $PSScriptRoot 'deployment-manifest.json'
    ) -PathType Leaf)
if ($sourceRehearsal -and $Apply) {
    throw 'source-tree supervisor rehearsal cannot Apply'
}

function Resolve-SupervisorDependencyPath {
    param(
        [Parameter(Mandatory)] [string] $RelativePath,
        [Parameter(Mandatory)] [string] $SourceRoot,
        [Parameter(Mandatory)] [bool] $SourceMode
    )

    $normalizedRelative = $RelativePath.Replace('/', '\').TrimStart('\')
    if ($SourceMode) {
        $bootstrapPrefix = 'tools-bootstrap\'
        if (-not $normalizedRelative.StartsWith(
                $bootstrapPrefix,
                [StringComparison]::OrdinalIgnoreCase
            )) {
            throw "source supervisor dependency is not bootstrap-mapped: $RelativePath"
        }
        $normalizedRelative = $normalizedRelative.Substring(
            $bootstrapPrefix.Length
        )
    }
    $root = [IO.Path]::GetFullPath($SourceRoot).TrimEnd('\')
    $candidate = [IO.Path]::GetFullPath((Join-Path $root $normalizedRelative))
    if (-not $candidate.StartsWith(
            $root + '\',
            [StringComparison]::OrdinalIgnoreCase
        )) {
        throw "supervisor dependency escapes its root: $RelativePath"
    }
    return $candidate
}
if (-not (Test-Path -LiteralPath $configFull -PathType Leaf)) {
    throw "supervisor configuration not found: $configFull"
}
[void](Assert-WdSupervisorPathWithoutReparse `
    -Path $configFull -ExpectedType Leaf)
$supervisorConfigSnapshot = Read-Utf8SupervisorSnapshot -Path $configFull
$loadedSupervisorConfigHash = [string]$supervisorConfigSnapshot.Hash
$configuration = [string]$supervisorConfigSnapshot.Text |
    ConvertFrom-Json -ErrorAction Stop
if ([string]$configuration.schema -cne 'wd.supervisor-loop.v2') {
    throw "unsupported supervisor configuration schema: $($configuration.schema)"
}
Assert-SupervisorBundleFileIntegrity -RelativePath 'wd_supervisor_loop.json'
$bundledSupervisorConfig = Join-Path $PSScriptRoot 'wd_supervisor_loop.json'
if (
    $loadedSupervisorConfigHash -cne
        (Get-FileHash -LiteralPath $bundledSupervisorConfig -Algorithm SHA256).Hash -or
    (Get-FileHash -LiteralPath $configFull -Algorithm SHA256).Hash -cne
        $loadedSupervisorConfigHash
) {
    throw 'supervisor config differs from the externally anchored bundle'
}

$runtimeRoot = [IO.Path]::GetFullPath((Get-RequiredText $configuration 'runtime_root'))
[void](Assert-WdSupervisorPathWithoutReparse `
    -Path $runtimeRoot -ExpectedType Directory)
$recoveryStateRoot = [IO.Path]::GetFullPath(
    (Get-RequiredText $configuration 'recovery_state_root')
).TrimEnd('\')
[void](Assert-WdSupervisorPathWithoutReparse `
    -Path $recoveryStateRoot -ExpectedType Directory)
if (-not $LogPath) {
    $LogPath = Get-RequiredText $configuration 'log_path'
}
$logFull = [IO.Path]::GetFullPath($LogPath)
Initialize-SupervisorLogParent -Path $logFull -Apply:$Apply

if ($null -eq $configuration.watchers) {
    throw 'supervisor configuration has no watchers object'
}
$watcherHostPolicy = Get-RequiredText $configuration.watchers 'host_policy'
$powerShellHost = Resolve-PowerShellChildHost -Policy $watcherHostPolicy
# Process identity matching is an admission boundary.  If the native argv
# parser is unavailable, abort before any reconciliation can launch a duplicate.
Initialize-WdSupervisorCommandLineParser

if ($null -eq $configuration.tools_consumer) {
    throw 'supervisor configuration has no tools_consumer object'
}
$tools = $configuration.tools_consumer
$toolsEnabled = [bool]$tools.enabled
$toolsAgent = ''
$toolsGeneration = ''
$toolsExpectedHead = ''
$toolsLauncher = ''
$configuredToolsLauncher = ''
$toolsConfig = ''
$toolsConflictPath = ''
$toolsPowerShellHost = ''
$toolsConversationSurface = 'none'
$toolsConversationPermissions = @{
    NetworkAccess = $false
    AdditionalWritableRoots = @()
}
if ($toolsEnabled) {
    $toolsAgent = Get-RequiredText $tools 'agent'
    $toolsConversationSurfaceProperty = $tools.PSObject.Properties[
        'conversation_surface'
    ]
    if ($null -ne $toolsConversationSurfaceProperty) {
        $toolsConversationSurface = [string]$toolsConversationSurfaceProperty.Value
    }
    if ($toolsConversationSurface -cnotin @('none', 'local_window', 'native_terminal')) {
        throw "unsupported Tools conversation_surface '$toolsConversationSurface'"
    }
    $toolsConversationPermissions =
        Get-WdSupervisorToolsConversationPermissions -Tools $tools
    $toolsExpectedHead = (Get-RequiredText $tools 'expected_head').ToLowerInvariant()
    if ($toolsExpectedHead -cnotmatch '^[0-9a-f]{40}$') {
        throw 'tools expected_head must be a full lowercase Git commit'
    }
    $toolsResumePolicy = Get-RequiredText $tools 'resume_policy'
    if ($toolsResumePolicy -cnotin @('pinned', 'current_worktree')) {
        throw "unsupported tools resume_policy: $toolsResumePolicy"
    }
    $toolsModel = Get-RequiredText $tools 'model'
    $toolsReasoningEffort = Get-RequiredText $tools 'reasoning_effort'
    if (
        $toolsModel -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}$' -or
        $toolsReasoningEffort -cnotin @('native', 'low', 'medium', 'high', 'xhigh', 'max') -or
        (($toolsModel -ceq 'native') -ne ($toolsReasoningEffort -ceq 'native')) -or
        ($toolsModel -ceq 'native' -and $toolsConversationSurface -cne 'native_terminal')
    ) {
        throw 'Tools model or reasoning effort is unsupported'
    }
    if (
        $toolsConversationSurface -ceq 'local_window' -and
        (
            $toolsAgent -cne 'codex-tools-1' -or
            $toolsReasoningEffort -cne 'high' -or
            (Get-RequiredText $tools 'sandbox') -cne 'workspace-write' -or
            (Get-RequiredText $tools 'approval_policy') -cne 'never'
        )
    ) {
        throw 'Tools local conversation differs from its pinned lane posture'
    }
    $toolsGeneration = Resolve-OwnBundleGeneration `
        -ScriptRoot $PSScriptRoot `
        -GitExecutable (Get-RequiredText $configuration.watchers 'git_executable')
    $configuredToolsLauncher = [IO.Path]::GetFullPath(
        (Get-RequiredText $tools 'launcher_script')
    )
    $toolsLauncher = [IO.Path]::GetFullPath(
        (Join-Path $PSScriptRoot 'start-wd-tools-consumer.ps1')
    )
    Assert-SupervisorBundleFileIntegrity `
        -RelativePath 'start-wd-tools-consumer.ps1'
    $configuredToolsConfig = [IO.Path]::GetFullPath(
        (Get-RequiredText $tools 'config_path')
    )
    $toolsConfig = if ($sourceRehearsal) {
        $configFull
    } else {
        $configuredToolsConfig
    }
    $toolsConflictPath = [IO.Path]::GetFullPath(
        (Get-RequiredText $tools 'replacement_conflict_path')
    )
    $readinessPath = [IO.Path]::GetFullPath(
        (Get-RequiredText $tools 'readiness_path')
    )
    if (
        -not (Split-Path -Parent $toolsConflictPath).Equals(
            (Split-Path -Parent $readinessPath),
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        [IO.Path]::GetExtension($toolsConflictPath) -cne '.json'
    ) {
        throw 'Tools replacement conflict marker is outside the readiness directory'
    }
    if (-not (Test-Path -LiteralPath $toolsLauncher -PathType Leaf)) {
        throw "required tools consumer launcher is missing: $toolsLauncher"
    }
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $toolsLauncher -ExpectedType Leaf)
    if (-not (Test-Path -LiteralPath $toolsConfig -PathType Leaf)) {
        throw "required tools consumer config is missing: $toolsConfig"
    }
    Assert-MachineToolsConfigExact -MachineConfigPath $toolsConfig
    Assert-SupervisorBundleFileIntegrity `
        -RelativePath 'start-wd-tools-consumer.ps1'
    $toolsValidationOutput = @(
        & $toolsLauncher `
            -ConfigPath $toolsConfig `
            -Generation $toolsGeneration `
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
        throw 'Tools consumer preflight returned no exact validation record'
    }
    $toolsValidation = $toolsValidation[0]
    $toolsValidationPinValid = if ($toolsResumePolicy -ceq 'current_worktree') {
        [string]$toolsValidation.branch -cmatch '^\S+$' -and
        [string]$toolsValidation.head -cmatch '^[0-9a-f]{40}$' -and
        [string]$toolsValidation.baseline_branch -ceq [string]$tools.expected_branch -and
        [string]$toolsValidation.baseline_head -ceq [string]$tools.expected_head
    }
    else {
        [string]$toolsValidation.branch -ceq [string]$tools.expected_branch -and
        [string]$toolsValidation.head -ceq $toolsExpectedHead
    }
    $expectedConversationRoots = @(
        $toolsConversationPermissions.AdditionalWritableRoots |
            ForEach-Object { [IO.Path]::GetFullPath([string]$_).TrimEnd('\') }
    )
    $validatedConversationRoots = @(
        $toolsValidation.conversation_additional_writable_roots |
            ForEach-Object { [string]$_ }
    )
    $validationNetworkProperty = $toolsValidation.PSObject.Properties[
        'conversation_network_access'
    ]
    $toolsConversationPermissionsValid = (
        $null -ne $validationNetworkProperty -and
        $validationNetworkProperty.Value -is [bool] -and
        [bool]$validationNetworkProperty.Value -eq
            [bool]$toolsConversationPermissions.NetworkAccess -and
        $expectedConversationRoots.Count -eq $validatedConversationRoots.Count -and
        @($expectedConversationRoots | Where-Object {
                $_ -cnotin $validatedConversationRoots
            }).Count -eq 0 -and
        @($validatedConversationRoots | Where-Object {
                $_ -cnotin $expectedConversationRoots
            }).Count -eq 0
    )
    $toolsConversationHashesValid = $true
    if ($toolsConversationSurface -ceq 'local_window') {
        foreach ($conversationCodeName in @(
                'Invoke-WdLaneTurnLoop.ps1',
                'Show-WdOperatorConversation.ps1',
                'Invoke-WdCodexConversationLoop.ps1'
            )) {
            $hashProperty =
                $toolsValidation.conversation_code_sha256.PSObject.Properties[
                    $conversationCodeName
                ]
            if (
                $null -eq $hashProperty -or
                [string]$hashProperty.Value -cnotmatch '^[0-9A-F]{64}$'
            ) {
                $toolsConversationHashesValid = $false
            }
        }
    }
    if (
        -not (Test-WdSupervisorJsonBooleanTrue `
            -Object $toolsValidation `
            -Name 'validated') -or
        [string]$toolsValidation.generation -cne $toolsGeneration -or
        -not $toolsValidationPinValid -or
        [string]$toolsValidation.resume_policy -cne $toolsResumePolicy -or
        [string]$toolsValidation.model -cne $toolsModel -or
        [string]$toolsValidation.reasoning_effort -cne $toolsReasoningEffort -or
        [string]$toolsValidation.conversation_surface -cne
            $toolsConversationSurface -or
        -not $toolsConversationPermissionsValid -or
        -not $toolsConversationHashesValid -or
        [string]$toolsValidation.target_state_id -cne 'wd-swarm-target-state-v1' -or
        -not ([string]$toolsValidation.readiness_path).Equals(
            $readinessPath,
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        -not ([string]$toolsValidation.worktree).Equals(
            [string]$tools.worktree,
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        -not (Test-WdSupervisorJsonBooleanTrue `
            -Object $toolsValidation `
            -Name 'require_dedicated_worktree') -or
        -not ([string]$toolsValidation.python_executable).Equals(
            [string]$tools.python_executable,
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        [string]$toolsValidation.codex_command_sha256 -cnotmatch
            '^[0-9A-F]{64}$' -or
        [string]$toolsValidation.python_executable_sha256 -cnotmatch
            '^[0-9A-F]{64}$' -or
        (Get-FileHash `
            -LiteralPath ([string]$toolsValidation.codex_command) `
            -Algorithm SHA256).Hash -cne
                [string]$toolsValidation.codex_command_sha256 -or
        (Get-FileHash `
            -LiteralPath ([string]$toolsValidation.python_executable) `
            -Algorithm SHA256).Hash -cne
                [string]$toolsValidation.python_executable_sha256
    ) {
        throw 'Tools consumer preflight does not match supervisor generation'
    }
    $toolsPowerShellHost = [IO.Path]::GetFullPath(
        [string]$toolsValidation.consumer_host
    )
    $stableWindowsPowerShell = [IO.Path]::GetFullPath(
        (Join-Path `
            ([Environment]::SystemDirectory) `
            'WindowsPowerShell\v1.0\powershell.exe')
    )
    if (
        -not $toolsPowerShellHost.Equals(
            $stableWindowsPowerShell,
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        -not (Test-Path -LiteralPath $toolsPowerShellHost -PathType Leaf)
    ) {
        throw 'Tools consumer preflight did not resolve stable Windows PowerShell'
    }
    if (Test-Path -LiteralPath $toolsConflictPath) {
        throw (
            'Tools replacement is blocked by persistent orphan-conflict marker: ' +
            $toolsConflictPath
        )
    }
}

$watcherReconciliationBlocked = $false
if ($null -eq $configuration.watchers) {
    throw 'supervisor configuration has no watchers object'
}
$watcherRelative = Get-RequiredText $configuration.watchers 'script_relative'
$watcherReaderRelative = `
    'tools-bootstrap\.agent-bridge\bin\BridgeIncrementalReader.ps1'
$watcherLogReaderRelative = `
    'tools-bootstrap\.agent-bridge\bin\BridgeLogReader.ps1'
if ([IO.Path]::IsPathRooted($watcherRelative)) {
    throw 'supervisor watcher script must be relative to the reboot bundle'
}
$watcherGitExecutable = Resolve-WdSupervisorGitApplication `
    -ConfiguredPath (Get-RequiredText $configuration.watchers 'git_executable')
$dependencyRoot = if ($sourceRehearsal) {
    Invoke-WdSupervisorGitCapture `
        -RepositoryRoot $PSScriptRoot `
        -Arguments @('rev-parse', '--show-toplevel') `
        -GitExecutable $watcherGitExecutable
} else {
    $PSScriptRoot
}
$watcherScript = Resolve-SupervisorDependencyPath `
    -RelativePath $watcherRelative `
    -SourceRoot $dependencyRoot `
    -SourceMode $sourceRehearsal
$watcherReaderPath = Resolve-SupervisorDependencyPath `
    -RelativePath $watcherReaderRelative `
    -SourceRoot $dependencyRoot `
    -SourceMode $sourceRehearsal
$watcherLogReaderPath = Resolve-SupervisorDependencyPath `
    -RelativePath $watcherLogReaderRelative `
    -SourceRoot $dependencyRoot `
    -SourceMode $sourceRehearsal
$bundlePrefix = [IO.Path]::GetFullPath($dependencyRoot).TrimEnd('\') + '\'
if (-not $watcherScript.StartsWith(
        $bundlePrefix,
        [StringComparison]::OrdinalIgnoreCase
    )) {
    throw "supervisor watcher script escapes the reboot bundle: $watcherRelative"
}
$watcherAgents = @(
    @($configuration.watchers.agents) |
        ForEach-Object { [string]$_ }
)
if ($watcherAgents.Count -eq 0) {
    throw 'supervisor watcher agent list must not be empty'
}
Assert-WdExactWatcherAgentSet -Agents $watcherAgents
$watcherConflictRoot = [IO.Path]::GetFullPath(
    (Get-RequiredText $configuration.watchers 'replacement_conflict_root')
)
$watcherSourceRepository = [IO.Path]::GetFullPath(
    (Get-RequiredText $configuration.watchers 'source_repo_root')
)
$watcherTargetGeneration = Resolve-OwnBundleGeneration `
    -ScriptRoot $PSScriptRoot `
    -GitExecutable $watcherGitExecutable
if (
    $toolsEnabled -and
    -not $watcherSourceRepository.Equals(
        [IO.Path]::GetFullPath((Get-RequiredText $tools 'primary_repo_root')),
        [StringComparison]::OrdinalIgnoreCase
    )
) {
    throw 'watcher source repository does not match the Tools source repository'
}
[void](Assert-WdSupervisorPathWithoutReparse `
    -Path $watcherSourceRepository -ExpectedType Directory)
Assert-WdRecoveryStatePaths `
    -RecoveryStateRoot $recoveryStateRoot `
    -WatcherConflictRoot $watcherConflictRoot `
    -ToolsEnabled $toolsEnabled `
    -ToolsConflictPath $toolsConflictPath `
    -ToolsReadinessPath $readinessPath
if (Test-Path -LiteralPath $watcherConflictRoot) {
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $watcherConflictRoot -ExpectedType Directory)
}
if (-not (Test-Path -LiteralPath $watcherScript -PathType Leaf)) {
    throw "required watcher source is missing: $watcherScript"
}
else {
    Assert-SupervisorBundleFileIntegrity -RelativePath $watcherRelative
    $watcherDependencies = @(
        @($configuration.watchers.dependency_relatives) |
            ForEach-Object {
                $dependency = [string]$_
                if ([string]::IsNullOrWhiteSpace($dependency)) {
                    throw 'supervisor watcher dependency must not be empty'
                }
                $dependency
            }
    )
    $expectedWatcherDependencies = @(
        $watcherReaderRelative,
        $watcherLogReaderRelative,
        'tools-bootstrap\.agent-bridge\bin\BridgeTelemetry.ps1',
        'tools-bootstrap\.agent-bridge\bin\BridgeEventClassifier.ps1',
        'tools-bootstrap\.agent-bridge\bin\BridgeRequestContract.ps1'
    )
    if (
        $watcherDependencies.Count -ne $expectedWatcherDependencies.Count -or
        @(Compare-Object `
            -ReferenceObject $expectedWatcherDependencies `
            -DifferenceObject $watcherDependencies `
            -CaseSensitive).Count -ne 0
    ) {
        throw 'supervisor watcher dependency set is not exact'
    }
    foreach ($watcherDependencyPath in @(
            $watcherReaderPath,
            $watcherLogReaderPath
        )) {
        if (-not (Test-Path -LiteralPath $watcherDependencyPath -PathType Leaf)) {
            throw "required watcher dependency is missing: $watcherDependencyPath"
        }
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $watcherDependencyPath -ExpectedType Leaf)
    }
    foreach ($watcherDependency in $watcherDependencies) {
        $dependencyPath=Resolve-SupervisorDependencyPath -RelativePath $watcherDependency -SourceRoot $dependencyRoot -SourceMode $sourceRehearsal
        [void](Assert-WdSupervisorPathWithoutReparse -Path $dependencyPath -ExpectedType Leaf)
        Assert-SupervisorBundleFileIntegrity -RelativePath $watcherDependency
    }
    $watcherBundleParent = [IO.Path]::GetFullPath(
        (Get-RequiredText $configuration 'bundle_store')
    ).TrimEnd('\')
    [void](Assert-WdSupervisorPathWithoutReparse `
        -Path $watcherBundleParent -ExpectedType Directory)
    if (
        -not $sourceRehearsal -and
        -not $watcherBundleParent.Equals(
            [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot)).TrimEnd('\'),
            [StringComparison]::OrdinalIgnoreCase
        )
    ) {
        throw 'deployed supervisor bundle store differs from its own parent'
    }

    if ($null -eq $configuration.driver_containment) {
        throw 'supervisor configuration has no driver_containment object'
    }
    $indexedWatchers = @{}
    if ($env:WD_SUPERVISED_WAKE_CONTEXT_PATH -or $env:WD_SUPERVISED_WAKE_CONTEXT_SHA256) {
        if (-not $BridgeWorkersOnly -or $sourceRehearsal) {
            throw 'Indexed supervisor wake requires the deployed Limited bootstrap'
        }
        foreach ($relative in 'Invoke-WdBridgePython.ps1', 'tools-bootstrap/tools/wd_wake_guard.ps1',
            'tools-bootstrap/tools/wd_wake_waiter_lease.ps1') {
            Assert-SupervisorBundleFileIntegrity -RelativePath $relative
        }
        . (Join-Path $PSScriptRoot 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1')
        $indexedWatchers = Get-WdSupervisorIndexedWatchers `
            -ContextPath $env:WD_SUPERVISED_WAKE_CONTEXT_PATH `
            -ContextSha256 $env:WD_SUPERVISED_WAKE_CONTEXT_SHA256 -Agents $watcherAgents
    }
    $driver = $configuration.driver_containment
    Invoke-WdReconciliationUnderDriverHold `
        -Driver $driver `
        -ReconciliationAction {
    $watcherConflictMessages = [Collections.Generic.List[string]]::new()
    $watcherReconciled = Invoke-WdWatcherReconcileLocked `
        -RuntimeRoot $runtimeRoot `
        -Action {
            $watcherProcessSnapshot = @(
                Get-CimInstance Win32_Process -ErrorAction Stop
            )
            $watcherProcesses = @(
                $watcherProcessSnapshot |
                    Where-Object {
                        $_.ProcessId -ne $selfPid -and
                        -not [string]::IsNullOrWhiteSpace(
                            [string]$_.CommandLine
                        )
                    }
            )
            $watcherPlans = [Collections.Generic.List[object]]::new()
            # Inspect the removed externally supervised Lead producer too.
            # Session-owned Start-Job workers do not have the canonical -File
            # invocation and are never adopted or stopped by this plan.
            $watcherPlanAgents=@($watcherAgents)+@('codex-lead-1')
            $leadWatcherDisposition = 'absent'
            foreach ($agent in $watcherPlanAgents) {
                if ($agent -cnotmatch '^[a-z][a-z0-9_-]{1,32}$') {
                    throw "invalid configured watcher identity: $agent"
                }
                $allAgentWatchers = @(
                    Get-AgentCommandProcesses `
                        $watcherProcesses `
                        'Watch-Bridge.ps1' `
                        $agent
                )
                if ($indexedWatchers.ContainsKey($agent) -and $indexedWatchers[$agent].NativeMonitorOwner) {
                    if ($allAgentWatchers.Count -or (Test-Path -LiteralPath (Join-Path $watcherConflictRoot "$agent.json"))) {
                        throw "Cannot hand $agent to native Monitor while a supervisor watcher or conflict marker exists"
                    }
                    continue
                }
                $exactAgentWatchers = @(
                    $allAgentWatchers |
                        Where-Object {
                            Test-WdCanonicalWatcherProcess `
                                -Process $_ `
                                -ExpectedExecutable $powerShellHost `
                                -ScriptPath $watcherScript `
                                -Agent $agent `
                                -RuntimeRoot $runtimeRoot -Indexed $indexedWatchers[$agent]
                        }
                )
                $replaceableAgentWatchers = @(
                    $allAgentWatchers |
                        Where-Object {
                            -not $indexedWatchers.ContainsKey($agent) -and (Test-WdReplaceableStaleWatcherProcess `
                                -Process $_ `
                                -ExpectedExecutable $powerShellHost `
                                -CurrentScriptPath $watcherScript `
                                -Agent $agent `
                                -RuntimeRoot $runtimeRoot `
                                -BundleParent $watcherBundleParent `
                                -SourceRepositoryRoot $watcherSourceRepository `
                                -GitExecutable $watcherGitExecutable)
                        }
                )
                $watcherConflictPath = Join-Path `
                    $watcherConflictRoot "$agent.json"
                $watcherConflictMarkerExists = Test-Path `
                    -LiteralPath $watcherConflictPath
                $watcherDisposition = Get-WdWatcherReconcileDisposition `
                    -AllCount $allAgentWatchers.Count `
                    -ExactCount $exactAgentWatchers.Count `
                    -ReplaceableCount $replaceableAgentWatchers.Count `
                    -ConflictMarkerExists $watcherConflictMarkerExists
                if ($agent -ceq 'codex-lead-1') {
                    # This supervisor has no certified read of the native Lead
                    # session producer, so it never claims one: a sole external
                    # Lead watcher is kept (PR1856 R1).
                    $watcherDisposition = Get-WdRetiredLeadWatcherDisposition `
                        -AllCount $allAgentWatchers.Count `
                        -ExactCount $exactAgentWatchers.Count `
                        -ReplaceableCount $replaceableAgentWatchers.Count `
                        -ConflictMarkerExists $watcherConflictMarkerExists `
                        -NewGenerationProducerVerified $false
                    $leadWatcherDisposition = $watcherDisposition
                    if ($watcherDisposition -ceq 'absent') { continue }
                    if ($watcherDisposition -ceq 'keep') {
                        $watcherPlans.Add([pscustomobject]@{
                            agent = $agent
                            action = 'current'
                            process = $allAgentWatchers[0]
                        })
                        $actions.Add(
                            "KEPT external supervised Lead watcher pid=$([int]$allAgentWatchers[0].ProcessId): " +
                            'new-generation native Lead session producer not verified'
                        )
                        continue
                    }
                }
                if ($watcherDisposition -ceq 'current') {
                    if (-not $Apply -and $indexedWatchers.ContainsKey($agent) -and
                        -not (Test-WdSupervisorIndexedWatcherReady -ProcessId $exactAgentWatchers[0].ProcessId `
                            -Agent $agent -Indexed $indexedWatchers[$agent])) {
                        $watcherConflictMessages.Add("watcher:$agent indexed readiness unavailable")
                        continue
                    }
                    $watcherPlans.Add([pscustomobject]@{
                        agent = $agent
                        action = 'current'
                        process = $exactAgentWatchers[0]
                    })
                    continue
                }
                if ($watcherDisposition -ceq 'launch') {
                    $watcherPlans.Add([pscustomobject]@{
                        agent = $agent
                        action = 'launch'
                        process = $null
                    })
                    continue
                }
                if ($watcherDisposition -cin @('replace','retire')) {
                    $replacementProcess = $allAgentWatchers[0]
                    $replacementHostKind = if (
                        [string]$replacementProcess.Name -ieq 'powershell.exe'
                    ) {
                        'WindowsPowerShell'
                    } else {
                        'Pwsh'
                    }
                    $replacementInvocation = Get-WdPowerShellFileInvocation `
                        -CommandLine ([string]$replacementProcess.CommandLine) `
                        -HostKind $replacementHostKind
                    $replacementScriptFull = [IO.Path]::GetFullPath(
                        [string]@($replacementInvocation.arguments)[5]
                    )
                    $replacementPrefix = $watcherBundleParent.TrimEnd('\') + '\'
                    $replacementRelative = $replacementScriptFull.Substring(
                        $replacementPrefix.Length
                    )
                    $staleGeneration=$watcherTargetGeneration
                    if ($exactAgentWatchers.Count -eq 0 -and $replacementRelative -cnotmatch (
                            '^(?<generation>[0-9a-f]{40})\\tools-bootstrap\\' +
                            '\.agent-bridge\\bin\\Watch-Bridge\.ps1$'
                        )) {
                        throw 'replaceable watcher lost its generation binding'
                    }
                    if ($exactAgentWatchers.Count -eq 0) { $staleGeneration=[string]$Matches['generation'] }
                    $watcherPlans.Add([pscustomobject]@{
                        agent = $agent
                        action = $watcherDisposition
                        process = $replacementProcess
                        stale_generation = $staleGeneration
                        conflict_path = $watcherConflictPath
                    })
                    continue
                }
                $ids = @(
                    $allAgentWatchers |
                        ForEach-Object { [string]$_.ProcessId }
                ) -join ','
                if (-not $ids) { $ids = '<none>' }
                $markerState = if ($watcherConflictMarkerExists) {
                    '; persistent replacement-conflict marker exists'
                } else {
                    ''
                }
                $watcherConflictMessages.Add(
                    "watcher:$agent count=$($allAgentWatchers.Count) " +
                    "exact=$($exactAgentWatchers.Count) " +
                    "replaceable=$($replaceableAgentWatchers.Count) pids=$ids" +
                    $markerState
                )
            }

            $createdWatcherReplacementMarkers = `
                [Collections.Generic.List[string]]::new()
            $watcherPlanExecuted = Invoke-WdWatcherFleetPlan `
                -Plans @($watcherPlans) `
                -ConflictMessages @($watcherConflictMessages) `
                -Apply:$Apply `
                -PrepareAction {
                    param([object[]] $plans)
                    foreach ($plan in @($plans | Where-Object {
                                [string]$_.action -cin @('replace','retire')
                            })) {
                        New-WdWatcherReplacementMarker `
                            -Path ([string]$plan.conflict_path) `
                            -Agent ([string]$plan.agent) `
                            -StaleProcess $plan.process `
                            -StaleGeneration ([string]$plan.stale_generation) `
                            -TargetGeneration $watcherTargetGeneration
                        $createdWatcherReplacementMarkers.Add(
                            [string]$plan.conflict_path
                        )
                        $actions.Add(
                            "MARKED watcher replacement:$($plan.agent) " +
                            "generation=$([string]$plan.stale_generation)"
                        )
                    }
                } `
                -ReportAction {
                    param($plan)
                    if ([string]$plan.action -ceq 'retire') {
                        $actions.Add("WOULD-RETIRE supervised watcher:$($plan.agent) pid=$([int]$plan.process.ProcessId)")
                    } elseif ([string]$plan.action -ceq 'replace') {
                        $actions.Add(
                            "WOULD-REPLACE stale-generation watcher:$($plan.agent) " +
                            "pid=$([int]$plan.process.ProcessId)"
                        )
                    }
                    else {
                        $actions.Add("WOULD-RELAUNCH watcher:$($plan.agent)")
                    }
                } `
                -StopAction {
                    param($plan)
                    [void](Stop-VerifiedProcessTree `
                        -RootProcess $plan.process `
                        -InitialProcesses $watcherProcessSnapshot `
                        -ConflictPath ([string]$plan.conflict_path))
                    $actions.Add(
                        "STOPPED stale-generation watcher:$($plan.agent) " +
                        "pid=$([int]$plan.process.ProcessId)"
                    )
                } `
                -LaunchAction {
                    param($plan)
                    Assert-SupervisorBundleFileIntegrity `
                        -RelativePath $watcherRelative
                    foreach ($watcherDependency in $watcherDependencies) {
                        Assert-SupervisorBundleFileIntegrity `
                            -RelativePath $watcherDependency
                    }
                    Start-WdSupervisorWatcherProcess -HostPath $powerShellHost -ScriptPath $watcherScript `
                        -Agent $plan.agent -RuntimeRoot $runtimeRoot -BundleRoot $PSScriptRoot `
                        -Indexed $indexedWatchers[$plan.agent]
                }
            if (-not $watcherPlanExecuted) {
                return
            }
            if ($Apply) {
                $watcherStartup = [Diagnostics.Stopwatch]::StartNew()
                Start-Sleep -Milliseconds 500
                $verifiedWatcherProcesses = @(
                    Get-CimInstance Win32_Process -ErrorAction Stop |
                        Where-Object {
                            $_.ProcessId -ne $selfPid -and
                            -not [string]::IsNullOrWhiteSpace(
                                [string]$_.CommandLine
                            )
                        }
                )
                foreach ($agent in $watcherPlanAgents) {
                    $allVerifiedAgentWatchers = @(
                        Get-AgentCommandProcesses `
                            $verifiedWatcherProcesses `
                            'Watch-Bridge.ps1' `
                            $agent
                    )
                    if ($indexedWatchers.ContainsKey($agent) -and $indexedWatchers[$agent].NativeMonitorOwner) {
                        if ($allVerifiedAgentWatchers.Count -or (Test-Path -LiteralPath (Join-Path $watcherConflictRoot "$agent.json"))) {
                            throw "Supervisor watcher conflict after native Monitor handoff for $agent"
                        }
                        continue
                    }
                    $exactVerifiedAgentWatchers = @(
                        $allVerifiedAgentWatchers |
                            Where-Object {
                                Test-WdCanonicalWatcherProcess `
                                    -Process $_ `
                                    -ExpectedExecutable $powerShellHost `
                                    -ScriptPath $watcherScript `
                                    -Agent $agent `
                                    -RuntimeRoot $runtimeRoot -Indexed $indexedWatchers[$agent]
                            }
                    )
                    if ($agent -ceq 'codex-lead-1') {
                        $leadPostResult = Get-WdLeadWatcherPostReconcileResult `
                            -Disposition $leadWatcherDisposition `
                            -RemainingCount $allVerifiedAgentWatchers.Count
                        if ($leadPostResult -ceq 'kept') {
                            $actions.Add('VERIFIED external supervised Lead watcher kept; session producer not certified')
                        } elseif ($leadPostResult -ceq 'retired') {
                            $actions.Add('VERIFIED no external supervised Lead watcher; session producer not certified')
                        } else {
                            $watcherConflictMessages.Add(
                                "supervised Lead watcher count=$($allVerifiedAgentWatchers.Count) " +
                                "after $leadWatcherDisposition"
                            )
                        }
                        continue
                    }
                    if (-not (Test-WdWatcherPostReconcileState `
                            -AllCount $allVerifiedAgentWatchers.Count `
                            -ExactCount $exactVerifiedAgentWatchers.Count)) {
                        $ids = @(
                            $allVerifiedAgentWatchers |
                                ForEach-Object { [string]$_.ProcessId }
                        ) -join ','
                        if (-not $ids) { $ids = '<none>' }
                        $watcherConflictMessages.Add(
                            "watcher:$agent post-reconcile count=" +
                            "$($allVerifiedAgentWatchers.Count) exact=" +
                            "$($exactVerifiedAgentWatchers.Count) pids=$ids"
                        )
                    }
                    elseif ($indexedWatchers.ContainsKey($agent)) {
                        $watcherPid = [int]$exactVerifiedAgentWatchers[0].ProcessId
                        $ready = $false
                        do {
                            $ready = Test-WdSupervisorIndexedWatcherReady -ProcessId $watcherPid `
                                -Agent $agent -Indexed $indexedWatchers[$agent]
                            if (-not $ready -and $watcherStartup.ElapsedMilliseconds -lt 10000) {
                                Start-Sleep -Milliseconds 50
                            }
                        } while (-not $ready -and $watcherStartup.ElapsedMilliseconds -lt 10000)
                        if ($ready) {
                            $actions.Add("VERIFIED indexed watcher:$agent pid=$watcherPid")
                        } else {
                            $watcherConflictMessages.Add("watcher:$agent pid=$watcherPid indexed readiness unavailable")
                        }
                    }
                    else {
                        $actions.Add(
                            "VERIFIED watcher:$agent " +
                            "pid=$([int]$exactVerifiedAgentWatchers[0].ProcessId)"
                        )
                    }
                }
                if ($watcherConflictMessages.Count -eq 0) {
                    foreach ($markerPath in $createdWatcherReplacementMarkers) {
                        Remove-WdWatcherReplacementMarker -Path $markerPath
                        $actions.Add("CLEARED watcher replacement marker:$markerPath")
                    }
                }
            }
        }
    if (-not $watcherReconciled) {
        $watcherConflictMessages.Add(
            'watcher reconciliation mutex is owned by another supervisor'
        )
    }
    if ($watcherConflictMessages.Count -gt 0) {
        foreach ($watcherConflictMessage in $watcherConflictMessages) {
            $actions.Add("CONFLICT $watcherConflictMessage")
        }
        $watcherReconciliationBlocked = $true
    }
}

if ($toolsEnabled -and -not $watcherReconciliationBlocked) {
    $toolsReconciled = Invoke-WdToolsReconcileLocked `
        -RuntimeRoot $runtimeRoot `
        -Action {
    $toolsProcessSnapshot = @(
        Get-CimInstance Win32_Process -ErrorAction Stop |
            Where-Object { $_.ProcessId -ne $selfPid }
    )
    # An unreadable host is not evidence that the Tools wrapper is absent.
    # Keep these candidates before filtering readable command lines; never
    # launch or replace a wrapper while ownership cannot be established.
    $opaqueToolsHosts = @(
        $toolsProcessSnapshot | Where-Object {
            [string]$_.Name -match '^(?i:powershell|pwsh)\.exe$' -and
            [string]::IsNullOrWhiteSpace([string]$_.CommandLine)
        }
    )
    $toolsProcesses = @(
        $toolsProcessSnapshot | Where-Object {
            -not [string]::IsNullOrWhiteSpace([string]$_.CommandLine)
        }
    )
    Assert-WdToolsLauncherGeneration -Processes $toolsProcesses `
        -AllowedPaths @($toolsLauncher, $configuredToolsLauncher)
    $wrapperProcesses = @(
        $toolsProcesses |
            Where-Object {
                if ([string]$_.Name -notmatch '^(?i:powershell|pwsh)\.exe$') {
                    return $false
                }
                $processHostKind = if ([string]$_.Name -ieq 'powershell.exe') {
                    'WindowsPowerShell'
                } else {
                    'Pwsh'
                }
                return (
                    (Test-NamedCommandLineArgument `
                        -CommandLine ([string]$_.CommandLine) `
                        -HostKind $processHostKind `
                        -Name 'File' `
                        -Value $toolsLauncher) -or
                    (Test-NamedCommandLineArgument `
                        -CommandLine ([string]$_.CommandLine) `
                        -HostKind $processHostKind `
                        -Name 'File' `
                        -Value $configuredToolsLauncher)
                )
            }
    )
    $configuredWrapperProcesses = @(
        $wrapperProcesses |
            Where-Object {
                $processHostKind = if ([string]$_.Name -ieq 'powershell.exe') {
                    'WindowsPowerShell'
                } else {
                    'Pwsh'
                }
                Test-NamedCommandLineArgument `
                    -CommandLine ([string]$_.CommandLine) `
                    -HostKind $processHostKind `
                    -Name 'ConfigPath' `
                    -Value $toolsConfig
            }
    )
    $exactWrapperProcesses = @(
        $configuredWrapperProcesses |
            Where-Object {
                $processHostKind = if ([string]$_.Name -ieq 'powershell.exe') {
                    'WindowsPowerShell'
                } else {
                    'Pwsh'
                }
                (Test-NamedCommandLineArgument `
                    -CommandLine ([string]$_.CommandLine) `
                    -HostKind $processHostKind `
                    -Name 'File' `
                    -Value $toolsLauncher) -and
                (Test-NamedCommandLineArgument `
                    -CommandLine ([string]$_.CommandLine) `
                    -HostKind $processHostKind `
                    -Name 'Generation' `
                    -Value $toolsGeneration)
            }
    )
    $readyWrapperProcesses = @(
        $exactWrapperProcesses |
            Where-Object {
                Test-ToolsWrapperReadiness `
                    -Process $_ `
                    -Tools $tools `
                    -Validation $toolsValidation `
                    -Generation $toolsGeneration `
                    -ConfigPath $toolsConfig `
                    -ReadinessPath $readinessPath
            }
    )
    $readyWrapperIds = @(
        $readyWrapperProcesses |
            ForEach-Object { [int]$_.ProcessId }
    )
    $startingWrapperProcesses = @(
        $exactWrapperProcesses |
            Where-Object { [int]$_.ProcessId -notin $readyWrapperIds }
    )
    $invalidReadinessWrapperIds = @(
        $startingWrapperProcesses |
            Where-Object {
                Test-ToolsReadinessTargetsProcess `
                    -Process $_ `
                    -Generation $toolsGeneration `
                    -ReadinessPath $readinessPath
            } |
            ForEach-Object { [int]$_.ProcessId }
    )
    $toolsStartupGraceSeconds = [int]$tools.codex_timeout_seconds + 60
    $graceWrapperProcesses = @(
        $startingWrapperProcesses |
            Where-Object {
                [int]$_.ProcessId -notin $invalidReadinessWrapperIds -and
                (Test-ToolsWrapperWithinStartupGrace `
                    -Process $_ `
                    -GraceSeconds $toolsStartupGraceSeconds)
            }
    )
    $graceWrapperIds = @(
        $graceWrapperProcesses |
            ForEach-Object { [int]$_.ProcessId }
    )
    $expiredWrapperProcesses = @(
        $startingWrapperProcesses |
            Where-Object { [int]$_.ProcessId -notin $graceWrapperIds }
    )
    $legacyConsumers = @(
        Get-AgentCommandProcesses `
            $toolsProcesses `
            'Start-AgentBridgeConsumerLoop.ps1' `
            $toolsAgent
    )
    $toolsArguments = @(
        '-NoProfile',
        '-STA',
        '-ExecutionPolicy', 'Bypass',
        '-File', $toolsLauncher,
        '-ConfigPath', $toolsConfig,
        '-Generation', $toolsGeneration
    )

    # Elevated shells are unreadable from this Limited task, so on an operator
    # desktop that runs elevated terminals several opaque hosts are normal. An
    # opaque host still blocks, except in three provable cases: the readiness
    # record names exactly one of them (the wrapper is alive but unreadable),
    # the recorded wrapper is gone and nothing readable claims the role, or one
    # readable native-terminal wrapper is ready and holds the role (below). A
    # duplicate that is still starting unseen is refused before native launch
    # by the wrapper's .wd-turn-codex-tools-1.lock and cold-start owner pointer.
    $opaqueReadinessTargets = @(
        $opaqueToolsHosts | Where-Object {
            Test-ToolsReadinessTargetsProcess -Process $_ `
                -Generation $toolsGeneration -ReadinessPath $readinessPath
        }
    )
    # The ready case: one readable, exact native-terminal wrapper whose readiness
    # is bound to its own PID, start time and generation, with no legacy
    # consumer and no opaque host named by that record. That wrapper acquired
    # the lifetime lock before writing readiness and holds it until it exits,
    # so an unseen duplicate fails at the lock before native launch. Nothing is
    # launched, stopped or replaced in this state; opaque ownership stays
    # unverified and is reported, not treated as a conflict. Without this, the
    # elevated -Auto restore, which is itself opaque here, can never pass its
    # scheduled-path health proof.
    $healthyNativeWrapper = (
        $toolsConversationSurface -ceq 'native_terminal' -and
        $readyWrapperProcesses.Count -eq 1 -and
        $exactWrapperProcesses.Count -eq 1 -and
        $wrapperProcesses.Count -eq 1 -and
        $legacyConsumers.Count -eq 0 -and
        $opaqueReadinessTargets.Count -eq 0
    )
    $opaqueHostsBlock = $opaqueToolsHosts.Count -gt 0 -and -not $healthyNativeWrapper -and -not (
        $toolsConversationSurface -ceq 'native_terminal' -and
        $opaqueReadinessTargets.Count -eq 0 -and
        $wrapperProcesses.Count -eq 0 -and $legacyConsumers.Count -eq 0 -and
        (Test-ToolsReadinessOwnerGone -Processes $toolsProcessSnapshot `
            -ReadinessPath $readinessPath)
    )
    if ($opaqueToolsHosts.Count -gt 0 -and -not $opaqueHostsBlock) {
        if ($healthyNativeWrapper) {
            $actions.Add("UNVERIFIED $($opaqueToolsHosts.Count) unreadable host(s) beside ready consumer-loop:${toolsAgent} pid=$([int]$readyWrapperProcesses[0].ProcessId); no process changes")
        } else {
            $actions.Add("IGNORED $($opaqueToolsHosts.Count) unreadable host(s) for consumer-loop:${toolsAgent}: recorded wrapper is gone")
        }
    }

    if ($opaqueHostsBlock) {
        if ($opaqueReadinessTargets.Count -eq 1 -and
            $wrapperProcesses.Count -eq 0 -and $legacyConsumers.Count -eq 0) {
            $actions.Add("UNVERIFIABLE consumer-loop:$toolsAgent unreadable host command line; no process changes")
        } else {
            $actions.Add("CONFLICT consumer-loop:$toolsAgent unreadable host ownership; no process changes")
        }
    }
    elseif ($readyWrapperProcesses.Count -eq 1 -and
        $exactWrapperProcesses.Count -eq 1 -and
        $wrapperProcesses.Count -eq 1 -and
        $legacyConsumers.Count -eq 0) {
        # Healthy: readiness is bound to this PID, start time, and generation.
    }
    elseif ($graceWrapperProcesses.Count -eq 1 -and
        $exactWrapperProcesses.Count -eq 1 -and
        $wrapperProcesses.Count -eq 1 -and
        $legacyConsumers.Count -eq 0) {
        $actions.Add(
            "STARTING consumer-loop:codex-tools-1 pid=$($graceWrapperProcesses[0].ProcessId)"
        )
    }
    elseif ($wrapperProcesses.Count -eq 1 -and
        $configuredWrapperProcesses.Count -eq 1 -and
        (
            $exactWrapperProcesses.Count -eq 0 -or
            $expiredWrapperProcesses.Count -eq 1
        ) -and
        $legacyConsumers.Count -eq 0) {
        $staleProcess = $wrapperProcesses[0]
        if ($toolsConversationSurface -ceq 'native_terminal') {
            throw "CONFLICT native Tools requires a controlled handoff of existing PID $($staleProcess.ProcessId); refusing to kill its conversation"
        }
        $replacementReason = if ($expiredWrapperProcesses.Count -eq 1) {
            'expired-startup'
        } else {
            'stale-generation'
        }
        if (-not $Apply) {
            $actions.Add(
                "WOULD-REPLACE $replacementReason consumer-loop:codex-tools-1 pid=$($staleProcess.ProcessId)"
            )
        }
        else {
            $stalePid = [int]$staleProcess.ProcessId
            $stoppedCount = Stop-VerifiedProcessTree `
                -RootProcess $staleProcess `
                -InitialProcesses $toolsProcesses `
                -ConflictPath $toolsConflictPath
            if ($stoppedCount -gt 0) {
                $actions.Add(
                    "STOPPED $replacementReason consumer-loop:codex-tools-1 tree=$stoppedCount pid=$stalePid"
                )
            }
            else {
                $actions.Add(
                    "STALE-EXITED consumer-loop:codex-tools-1 pid=$stalePid"
                )
            }
            Assert-MachineToolsConfigExact -MachineConfigPath $toolsConfig
            Assert-SupervisorBundleFileIntegrity `
                -RelativePath 'start-wd-tools-consumer.ps1'
            Start-OutOfTaskJobPowerShell `
                $toolsPowerShellHost `
                $toolsArguments `
                'consumer-loop:codex-tools-1'
        }
    }
    elseif ($wrapperProcesses.Count -gt 0 -or $legacyConsumers.Count -gt 0) {
        $wrapperIds = @($wrapperProcesses | ForEach-Object { [string]$_.ProcessId }) -join ','
        $legacyIds = @($legacyConsumers | ForEach-Object { [string]$_.ProcessId }) -join ','
        $actions.Add(
            "CONFLICT tools consumer wrappers=$wrapperIds legacy=$legacyIds; no duplicate launched"
        )
    }
    elseif (-not $Apply) {
        $actions.Add('WOULD-RELAUNCH consumer-loop:codex-tools-1')
    }
    else {
        Assert-MachineToolsConfigExact -MachineConfigPath $toolsConfig
        Assert-SupervisorBundleFileIntegrity `
            -RelativePath 'start-wd-tools-consumer.ps1'
        Start-OutOfTaskJobPowerShell `
            $toolsPowerShellHost `
            $toolsArguments `
            'consumer-loop:codex-tools-1' `
            -VisibleTerminal:($toolsConversationSurface -ceq 'native_terminal')
    }
        }
    if (-not $toolsReconciled) {
        $actions.Add(
            'CONFLICT Tools reconciliation mutex is owned by another supervisor'
        )
    }
}
elseif ($toolsEnabled) {
    $actions.Add(
        'SKIPPED Tools reconciliation because watcher reconciliation is conflicted'
    )
}
        }

$bridgeNote = 'bridge-last-event-age=unknown'
try {
    $eventsPath = Join-Path $runtimeRoot 'shared\events.jsonl'
    if (Test-Path -LiteralPath $eventsPath -PathType Leaf) {
        [void](Assert-WdSupervisorPathWithoutReparse `
            -Path $eventsPath -ExpectedType Leaf)
        Assert-SupervisorBundleFileIntegrity -RelativePath $watcherReaderRelative
        Assert-SupervisorBundleFileIntegrity -RelativePath $watcherLogReaderRelative
        . $watcherReaderPath
        $freshnessResult = Read-BridgeEventTail -Path $eventsPath -MaxLines 80
        if ($freshnessResult.status -in @('BLOCKED', 'RETRY')) {
            throw "bridge freshness snapshot unavailable: $($freshnessResult.reason)"
        }
        $newest = $null
        foreach ($event in @($freshnessResult.rows)) {
            try {
                $timestamp = [string]$event.ts_utc
                if ($timestamp) {
                    $candidate = [DateTimeOffset]::Parse(
                        $timestamp,
                        [Globalization.CultureInfo]::InvariantCulture,
                        [Globalization.DateTimeStyles]::AssumeUniversal
                    ).UtcDateTime
                    if ($null -eq $newest -or $candidate -gt $newest) {
                        $newest = $candidate
                    }
                }
            }
            catch {
                # One malformed timestamp cannot hide other valid rows.
            }
        }
        if ($null -ne $newest) {
            $ageMinutes = ([DateTime]::UtcNow - $newest).TotalMinutes
            $bridgeNote = 'bridge-last-event-age={0:N1}min' -f $ageMinutes
            if ($ageMinutes -gt 30) {
                $actions.Add("ALERT bridge quiet for $([int]$ageMinutes)min")
            }
        }
    }
}
catch {
    $actions.Add("WARN bridge freshness check failed: $($_.Exception.Message)")
}

$mode = if ($Apply) { 'APPLY' } else { 'dry-run' }
$timestampUtc = [DateTime]::UtcNow.ToString(
    'yyyy-MM-ddTHH:mm:ssZ',
    [Globalization.CultureInfo]::InvariantCulture
)
$summary = if ($actions.Count -eq 0) {
    'all configured helpers healthy; driver HOLD verified'
}
else {
    $actions -join '; '
}
$line = "[$timestampUtc] [$mode] host=$powerShellHost; $bridgeNote :: $summary"
Write-SupervisorLogLine -Path $logFull -Line $line -Apply:$Apply
$line
$conflicts = @($actions | Where-Object { [string]$_ -cmatch '^CONFLICT\s' })
if ($conflicts.Count -gt 0) {
    throw "supervisor reconciliation conflict: $($conflicts -join '; ')"
}
