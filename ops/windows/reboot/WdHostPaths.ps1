#requires -Version 5.1

function Assert-WdHostLocalPath {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $Field,
        [switch] $PersistentRoot,
        [switch] $RequireMissingImplicitConfig
    )

    # Only the default-profile absence check can inspect metadata outside C:.
    $pathPattern = if ($RequireMissingImplicitConfig) { '^[A-Z]:\\.+$' } else { '^C:\\.+$' }
    if ($Path -notmatch $pathPattern -or $Path.Substring(3) -match '[<>:"/|?*\x00-\x1f]') {
        throw "Host path '$Field' must be an absolute local C: path."
    }
    $parts = $Path.Substring(3).Split('\')
    foreach ($part in $parts) {
        if (-not $part -or $part -match '[ .]$' -or $part -match '^(?:CON|PRN|AUX|NUL|COM[1-9\u00B9\u00B2\u00B3]|LPT[1-9\u00B9\u00B2\u00B3])(?:\.|$)') {
            throw "Host path '$Field' is not canonical."
        }
    }
    if (-not [IO.Path]::GetFullPath($Path).Equals($Path, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Host path '$Field' is not canonical."
    }
    if ($PersistentRoot) {
        $drive = [IO.DriveInfo]::new('C:\')
        if ($drive.DriveType -ne [IO.DriveType]::Fixed) {
            throw "Host path '$Field' requires the persistent C: drive."
        }
        foreach ($tempPath in @([IO.Path]::GetTempPath(), $env:TEMP, $env:TMP)) {
            if ([string]::IsNullOrWhiteSpace($tempPath)) { continue }
            $tempRoot = [IO.Path]::GetFullPath($tempPath).TrimEnd('\')
            if ($Path.Equals($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
                $Path.StartsWith($tempRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
                throw "Host path '$Field' cannot be in a temporary directory."
            }
        }
        if ($parts -match '\.zip$') {
            throw "Host path '$Field' cannot be in an archive extraction directory."
        }
    }

    $current = $Path.Substring(0, 3)
    if ($RequireMissingImplicitConfig) {
        $configDrive = [IO.DriveInfo]::new($current)
        if ($configDrive.DriveType -ne [IO.DriveType]::Fixed -or -not $configDrive.IsReady) {
            throw 'The implicit host config location is not on a ready local fixed drive.'
        }
    }
    foreach ($part in $parts) {
        $current = [IO.Path]::Combine($current, $part)
        try {
            $attributes = [IO.File]::GetAttributes($current)
        } catch [IO.FileNotFoundException] {
            return
        } catch [IO.DirectoryNotFoundException] {
            return
        }
        if (($attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Host path '$Field' contains a reparse point."
        }
        $entry = Get-Item -LiteralPath $current -Force -ErrorAction Stop
        if (-not $entry.Name.Equals($part, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Host path '$Field' must use canonical component names."
        }
        $isDirectory = ($attributes -band [IO.FileAttributes]::Directory) -ne 0
        if ($current -ine $Path -and -not $isDirectory) {
            throw "Host path '$Field' has a non-directory ancestor."
        }
        if ($current -ieq $Path -and $isDirectory -ne [bool]$PersistentRoot) {
            throw "Host path '$Field' has the wrong file type."
        }
    }
    if ($RequireMissingImplicitConfig) {
        throw 'The implicit host config exists outside C:. Use an explicit C: configuration file.'
    }
}

function Read-WdHostPathValues {
    param(
        [Parameter(Mandatory)] [byte[]] $Bytes,
        [Parameter(Mandatory)] [string[]] $PathFields
    )

    Add-Type -AssemblyName System.Runtime.Serialization
    $quotas = [Xml.XmlDictionaryReaderQuotas]::new()
    $quotas.MaxDepth = 4
    $document = [Xml.XmlDocument]::new()
    $reader = [Runtime.Serialization.Json.JsonReaderWriterFactory]::CreateJsonReader($Bytes, $quotas)
    try {
        $document.Load($reader)
    } finally {
        $reader.Dispose()
    }

    $root = $document.DocumentElement
    if ($null -eq $root -or $root.GetAttribute('type') -cne 'object') {
        throw 'The host config must contain a JSON object.'
    }
    $fields = @('schema') + $PathFields
    $values = [Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
    foreach ($entry in $root.ChildNodes) {
        $name = $entry.Name
        if ($name -cnotin $fields -or $entry.GetAttribute('type') -cne 'string' -or $values.ContainsKey($name)) {
            throw 'The host config contains an unknown, duplicate, or non-string field.'
        }
        $values.Add($name, $entry.InnerText)
    }
    foreach ($name in $fields) {
        if (-not $values.ContainsKey($name) -or [string]::IsNullOrWhiteSpace($values[$name])) {
            throw "The host config is missing '$name'."
        }
    }
    if ($values['schema'] -cne 'wd.host-paths.v1') {
        throw 'The host config schema is unsupported.'
    }
    [void]$values.Remove('schema')
    return ,$values
}

function Get-WdLegacyHostPaths {
    param([pscustomobject] $Fleet, [pscustomobject] $Supervisor)

    $lead = @($Fleet.lanes | Where-Object { $_.agent -ceq 'codex-lead-1' })
    if ($lead.Count -ne 1) { throw 'The fleet template must have exactly one Lead lane.' }
    return [ordered]@{
        machine_root = 'C:\Python'
        primary_repo_root = $Fleet.primary_repo_root
        bridge_runtime_root = $Fleet.runtime_root
        bundle_store = $Supervisor.bundle_store
        handshake_root = $Fleet.handshake_root
        lane_worktrees_root = [IO.Path]::GetDirectoryName($Fleet.tools_supervisor.worktree)
        git_executable = $Fleet.git_executable
        bridge_python_executable = $Fleet.bridge_python.executable
        codex_config_path = $lead[0].conversation_config_baseline.path
    }
}

function Get-WdDefaultHostConfigPath {
    $profileRoot = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
    if (-not $profileRoot) { throw 'Local Application Data path is unavailable.' }
    [IO.Path]::Combine($profileRoot, 'WaggleDance', 'wd-host.json')
}

function Resolve-WdHostPaths {
    <#
    The legacy inputs are the trusted fleet and supervisor templates. Keep the
    defaults verbatim. The optional local config supplies only path values.
    A caller that needs the same layout across privilege contexts must bind
    ConfigSha256 and the resolved values into its verified staging input.
    #>
    param(
        [Parameter(Mandatory)] [pscustomobject] $LegacyFleet,
        [Parameter(Mandatory)] [pscustomobject] $LegacySupervisor,
        [string] $HostConfigPath
    )

    $fields = @(
        'machine_root', 'primary_repo_root', 'bridge_runtime_root', 'bundle_store',
        'handshake_root', 'lane_worktrees_root', 'git_executable', 'bridge_python_executable',
        'codex_config_path'
    )
    $implicit = -not $PSBoundParameters.ContainsKey('HostConfigPath')
    if ($implicit) { $HostConfigPath = Get-WdDefaultHostConfigPath }

    $stream = $null
    if ($implicit -and $HostConfigPath -notmatch '^C:\\') {
        Assert-WdHostLocalPath -Path $HostConfigPath -Field 'host config' -RequireMissingImplicitConfig
    } else {
        Assert-WdHostLocalPath -Path $HostConfigPath -Field 'host config'
        try {
            $stream = [IO.File]::Open($HostConfigPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
        } catch [IO.FileNotFoundException] {
            $stream = $null
        } catch [IO.DirectoryNotFoundException] {
            $stream = $null
        }
    }

    $hash = $null
    if ($null -eq $stream) {
        $defaults = Get-WdLegacyHostPaths -Fleet $LegacyFleet -Supervisor $LegacySupervisor
        $values = [Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
        foreach ($name in $fields) {
            if ($defaults[$name] -isnot [string] -or [string]::IsNullOrWhiteSpace($defaults[$name])) {
                throw "The trusted template does not define '$name'."
            }
            $values.Add($name, $defaults[$name])
        }
    } else {
        try {
            $length = $stream.Length
            if ($length -lt 1 -or $length -gt 16384) { throw 'The host config size is invalid.' }
            $bytes = [byte[]]::new([int]$length)
            $offset = 0
            while ($offset -lt $length) {
                $read = $stream.Read($bytes, $offset, $bytes.Length - $offset)
                if ($read -eq 0) { throw 'The host config changed during the read.' }
                $offset += $read
            }
        } finally {
            $stream.Dispose()
        }

        $values = Read-WdHostPathValues -Bytes $bytes -PathFields $fields
        foreach ($field in $fields) {
            $persistent = $field.EndsWith('_root') -or $field -ceq 'bundle_store'
            Assert-WdHostLocalPath -Path $values[$field] -Field $field -PersistentRoot:$persistent
        }

        $sha256 = [Security.Cryptography.SHA256]::Create()
        try {
            $hash = [BitConverter]::ToString($sha256.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant()
        } finally {
            $sha256.Dispose()
        }
    }

    [pscustomobject]@{
        Paths = [Collections.ObjectModel.ReadOnlyDictionary[string,string]]::new($values)
        ConfigSha256 = $hash
    }
}

function Set-WdHostBundlePathFields {
    param(
        [Parameter(Mandatory)] [pscustomobject] $Document,
        [Parameter(Mandatory)] [System.Collections.IDictionary] $Fields,
        [Parameter(Mandatory)] $Legacy,
        [Parameter(Mandatory)] $Resolved
    )

    foreach ($key in $Fields.Keys) {
        $property = $Document.PSObject.Properties[$key]
        $pathKey = $Fields[$key]
        $from = [string]$Legacy[$pathKey]
        $to = [string]$Resolved[$pathKey]
        if ($null -eq $property -or $property.Value -isnot [string] -or -not $from -or -not $to) {
            throw "Fleet path field '$key' is missing from its expected mapping."
        }
        $value = $property.Value
        if ($value.Equals($from, [StringComparison]::OrdinalIgnoreCase)) {
            $property.Value = $to
        } elseif ($value.StartsWith($from + '\', [StringComparison]::OrdinalIgnoreCase)) {
            $property.Value = $to + $value.Substring($from.Length)
        } else {
            throw "Fleet path field '$key' does not use its expected source root."
        }
    }
}

function ConvertTo-WdHostBundleFiles {
    <#
    Renders candidate bytes from the committed templates. This does not select
    commands for the installer or authorize an executable at a new path.
    Consumers must verify executable pins before execution and hash the
    rendered bytes in the externally anchored bundle.
    #>
    param(
        [Parameter(Mandatory)] [byte[]] $FleetBytes,
        [Parameter(Mandatory)] [byte[]] $SupervisorBytes,
        [string] $HostConfigPath
    )

    $encoding = [Text.UTF8Encoding]::new($false, $true)
    $jsonArgs = @{ ErrorAction = 'Stop' }
    if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) {
        $jsonArgs.DateKind = 'String'
    }
    $fleet = ConvertFrom-Json -InputObject ($encoding.GetString($FleetBytes).TrimStart([char]0xFEFF)) @jsonArgs
    $supervisor = ConvertFrom-Json -InputObject ($encoding.GetString($SupervisorBytes).TrimStart([char]0xFEFF)) @jsonArgs
    $resolveArgs = @{ LegacyFleet = $fleet; LegacySupervisor = $supervisor }
    if ($PSBoundParameters.ContainsKey('HostConfigPath')) { $resolveArgs.HostConfigPath = $HostConfigPath }
    $layout = Resolve-WdHostPaths @resolveArgs
    if ($null -eq $layout.ConfigSha256) {
        return [pscustomobject]@{ FleetBytes = $FleetBytes; SupervisorBytes = $SupervisorBytes; ConfigSha256 = $null; Paths = $layout.Paths }
    }
    $legacy = Get-WdLegacyHostPaths -Fleet $fleet -Supervisor $supervisor
    $legacyRecoveryRoot = [IO.Path]::GetDirectoryName($legacy['handshake_root'])
    if (-not $legacyRecoveryRoot.Equals($supervisor.recovery_state_root, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Fleet handshakes and supervisor recovery files do not share their expected parent.'
    }
    # Readiness and replacement markers are siblings of the handshake directory.
    $legacy.Add('recovery_state_root', $legacyRecoveryRoot)
    $recoveryRoot = [IO.Path]::GetDirectoryName($layout.Paths['handshake_root'])
    Assert-WdHostLocalPath -Path $recoveryRoot -Field 'recovery_state_root' -PersistentRoot
    $resolved = @{ recovery_state_root = $recoveryRoot }
    foreach ($key in $layout.Paths.Keys) { $resolved[$key] = $layout.Paths[$key] }
    $relocate = @{ Legacy = $legacy; Resolved = $resolved }
    Set-WdHostBundlePathFields -Document $fleet -Fields @{
        git_executable = 'git_executable'
        primary_repo_root = 'primary_repo_root'
        repo_common_git_dir = 'primary_repo_root'
        runtime_root = 'bridge_runtime_root'
        handshake_root = 'handshake_root'
        grok_output_directory = 'machine_root'
        grok_markdown = 'machine_root'
    } @relocate
    # The committed allowlist describes this installation's native processes.
    # An explicit layout has no authority to carry them over or add entries.
    $fleet.external_native_runners = @()
    Set-WdHostBundlePathFields -Document $fleet.bridge_python -Fields @{ executable = 'bridge_python_executable' } @relocate
    Set-WdHostBundlePathFields -Document $fleet.state_precedence -Fields @{
        current_state_pointer = 'machine_root'
        historical_base_state = 'machine_root'
        roles = 'machine_root'
        current_handoff = 'machine_root'
        gpu_guide = 'machine_root'
    } @relocate
    Set-WdHostBundlePathFields -Document $fleet.tools_supervisor -Fields @{
        snapshot_path = 'machine_root'
        supervisor_script = 'machine_root'
        launcher_script = 'machine_root'
        config_path = 'machine_root'
        readiness_path = 'recovery_state_root'
        replacement_conflict_path = 'recovery_state_root'
        worktree = 'lane_worktrees_root'
        python_executable = 'bridge_python_executable'
    } @relocate
    Set-WdHostBundlePathFields -Document $fleet.merge_driver_containment -Fields @{ legacy_script = 'machine_root' } @relocate
    foreach ($lane in $fleet.lanes) {
        $worktreeRoot = 'lane_worktrees_root'
        if ($lane.agent -ceq 'codex-lead-1') {
            $worktreeRoot = 'primary_repo_root'
            Set-WdHostBundlePathFields -Document $lane.conversation_config_baseline -Fields @{ path = 'codex_config_path' } @relocate
        }
        Set-WdHostBundlePathFields -Document $lane -Fields @{
            worktree = $worktreeRoot
            prompt = 'machine_root'
            handoff = 'machine_root'
        } @relocate
    }
    Set-WdHostBundlePathFields -Document $supervisor -Fields @{
        bundle_store = 'bundle_store'
        runtime_root = 'bridge_runtime_root'
        recovery_state_root = 'recovery_state_root'
        log_path = 'machine_root'
    } @relocate
    foreach ($watcher in $supervisor.watchers) {
        Set-WdHostBundlePathFields -Document $watcher -Fields @{
            git_executable = 'git_executable'
            source_repo_root = 'primary_repo_root'
            replacement_conflict_root = 'recovery_state_root'
        } @relocate
    }
    Set-WdHostBundlePathFields -Document $supervisor.tools_consumer -Fields @{
        launcher_script = 'machine_root'
        config_path = 'machine_root'
        worktree = 'lane_worktrees_root'
        readiness_path = 'recovery_state_root'
        replacement_conflict_path = 'recovery_state_root'
        primary_repo_root = 'primary_repo_root'
        expected_common_git_dir = 'primary_repo_root'
        python_executable = 'bridge_python_executable'
        log_dir = 'lane_worktrees_root'
    } @relocate
    # Keep the original single report-directory permission relative to the
    # validated machine root. The host config never supplies a permission list.
    $tools = $supervisor.tools_consumer
    $permissions = $tools.conversation_permissions
    $legacyPrefix = $legacy['machine_root'] + '\'
    $newPrefix = $resolved['machine_root'] + '\'
    $reportName = 'grok-scout-reports'
    $writableRoots = $permissions.additional_writable_roots
    if ($writableRoots -isnot [array] -or $writableRoots.Count -ne 1 -or
        $writableRoots[0] -cne ($legacyPrefix + $reportName)) {
        throw 'The Tools report directory violates the portable relocation contract.'
    }
    $reportRoot = $newPrefix + $reportName
    Assert-WdHostLocalPath -Path $reportRoot -Field 'Tools report directory' -PersistentRoot
    $permissions.additional_writable_roots = @($reportRoot)

    # Validate the exact installed-file references before substituting their
    # common root. All other prompt text stays byte-identical after decoding.
    $promptPaths = @(
        'WD_REBOOT_STATE_CURRENT.md'
        'WD_AGENT_3PACK_ROLES.md'
        'wd-agent-prompts\codex-tools-1.md'
        'WD_SWARM_PARALLEL_POLICY_V1.md'
        'WD_RESTART_HANDOFF.md'
        'wd-agent-prompts\handoff\codex-tools-1.md'
        'Write-WdLaneCurrentState.ps1'
    )
    $prompt = $tools.prompt
    if ($prompt -isnot [string] -or
        [regex]::Matches($prompt, [regex]::Escape($legacyPrefix)).Count -ne $promptPaths.Count) {
        throw 'The Tools prompt paths violate the portable relocation contract.'
    }
    foreach ($relative in $promptPaths) {
        $pathPattern = [regex]::Escape($legacyPrefix + $relative) + '(?=$|[,\s]|\.(?:\s|$))'
        if ([regex]::Matches($prompt, $pathPattern).Count -ne 1) {
            throw 'The Tools prompt paths violate the portable relocation contract.'
        }
    }
    $tools.prompt = $prompt.Replace($legacyPrefix, $newPrefix)
    Set-WdHostBundlePathFields -Document $supervisor.driver_containment -Fields @{ legacy_script_path = 'machine_root' } @relocate

    [pscustomobject]@{
        FleetBytes = $encoding.GetBytes(($fleet | ConvertTo-Json -Depth 32) + [Environment]::NewLine)
        SupervisorBytes = $encoding.GetBytes(($supervisor | ConvertTo-Json -Depth 32) + [Environment]::NewLine)
        ConfigSha256 = $layout.ConfigSha256
        Paths = $layout.Paths
    }
}
