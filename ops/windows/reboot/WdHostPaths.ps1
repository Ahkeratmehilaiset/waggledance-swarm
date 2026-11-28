#requires -Version 5.1

function Assert-WdHostLocalPath {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $Field,
        [switch] $PersistentRoot
    )

    if ($Path -notmatch '^C:\\.+$' -or $Path.Substring(3) -match '[<>:"/|?*\x00-\x1f]') {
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

    $current = 'C:\'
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
    if (-not $PSBoundParameters.ContainsKey('HostConfigPath')) {
        $profile = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
        if (-not $profile) { throw 'Local Application Data path is unavailable.' }
        $HostConfigPath = [IO.Path]::Combine($profile, 'WaggleDance', 'wd-host.json')
    }
    Assert-WdHostLocalPath -Path $HostConfigPath -Field 'host config'
    try {
        $stream = [IO.File]::Open($HostConfigPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    } catch [IO.FileNotFoundException] {
        $stream = $null
    } catch [IO.DirectoryNotFoundException] {
        $stream = $null
    }

    $hash = $null
    if ($null -eq $stream) {
        $lead = @($LegacyFleet.lanes | Where-Object { $_.agent -ceq 'codex-lead-1' })
        if ($lead.Count -ne 1) { throw 'The fleet template must have exactly one Lead lane.' }
        $defaults = [ordered]@{
            machine_root = 'C:\Python'
            primary_repo_root = $LegacyFleet.primary_repo_root
            bridge_runtime_root = $LegacyFleet.runtime_root
            bundle_store = $LegacySupervisor.bundle_store
            handshake_root = $LegacyFleet.handshake_root
            lane_worktrees_root = [IO.Path]::GetDirectoryName($LegacyFleet.tools_supervisor.worktree)
            git_executable = $LegacyFleet.git_executable
            bridge_python_executable = $LegacyFleet.bridge_python.executable
            codex_config_path = $lead[0].conversation_config_baseline.path
        }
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
