# Read-only, pinned fleet roster validation; contains no launch operations.

function Open-WdWakeRosterAuxiliaryPin {
    param([string] $BundleRoot, [object] $FilePins)
    # Preserve the pre-existing share-read-only pin until fleet publication ends.
    $name = 'WdWorkerLanes.ps1'
    $pin = $FilePins.PSObject.Properties[$name]
    if ($null -eq $pin -or [string]$pin.Value -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw "Missing deployment hash for $name"
    }
    $path = Join-Path $BundleRoot $name
    [void](Assert-WdFleetPathWithoutReparse -Path $path -TrustedRoot $BundleRoot -ExpectedType Leaf)
    $stream = [IO.File]::Open($path, 'Open', 'Read', 'Read')
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '')
        if ($digest -ine $pin.Value) { throw "Deployment hash mismatch for $name" }
        return $stream
    } catch {
        $stream.Dispose()
        throw
    } finally { $sha.Dispose() }
}

function Get-WdWorkerSha256 {
    param([Parameter(Mandatory)] [AllowEmptyCollection()] [byte[]] $Bytes)

    $digest = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($digest.ComputeHash($Bytes)).Replace('-', '')
    }
    finally {
        $digest.Dispose()
    }
}

function ConvertFrom-WdWorkerJsonBytes {
    param([Parameter(Mandatory)] [AllowEmptyCollection()] [byte[]] $Bytes)

    return [Text.Encoding]::UTF8.GetString($Bytes).TrimStart([char]0xFEFF) |
        ConvertFrom-Json -ErrorAction Stop
}

function Read-WdWorkerPinnedBytes {
    # Returns the bytes that were hashed, so the caller parses exactly what the package pins.
    param(
        [Parameter(Mandatory)] [string] $BundleRoot,
        [Parameter(Mandatory)] [object] $Deployment,
        [Parameter(Mandatory)] [string] $RelativeName
    )

    $property = $Deployment.files.PSObject.Properties[$RelativeName]
    if ($null -eq $property -or [string]$property.Value -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw "worker lane bundle does not pin: $RelativeName"
    }
    $path = Join-Path $BundleRoot $RelativeName.Replace('/', [IO.Path]::DirectorySeparatorChar)
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "worker lane bundle file is missing: $RelativeName"
    }
    if (([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "worker lane bundle file is a reparse point: $RelativeName"
    }
    $bytes = [IO.File]::ReadAllBytes($path)
    if ((Get-WdWorkerSha256 -Bytes $bytes) -cne ([string]$property.Value).ToUpperInvariant()) {
        throw "worker lane bundle integrity mismatch: $RelativeName"
    }
    return , $bytes
}

function Get-WdWakeFleetRoster {
    # Reads and checks the installed package. Throws on any mismatch; never repairs.
    param(
        [Parameter(Mandatory)] [string] $BundleRoot,
        [AllowEmptyString()] [string] $ExpectedManifestHash = ''
    )

    if ($ExpectedManifestHash -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw 'worker lane deployment manifest is not externally anchored'
    }
    $manifestPath = Join-Path $BundleRoot 'deployment-manifest.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw 'worker lanes start only from an installed package: deployment-manifest.json is missing'
    }
    $manifestBytes = [IO.File]::ReadAllBytes($manifestPath)
    if ((Get-WdWorkerSha256 -Bytes $manifestBytes) -cne $ExpectedManifestHash.ToUpperInvariant()) {
        throw 'worker lane deployment manifest is not externally anchored'
    }
    $deployment = ConvertFrom-WdWorkerJsonBytes -Bytes $manifestBytes
    if ($null -eq $deployment.PSObject.Properties['files']) {
        throw 'worker lane deployment manifest has no file hashes'
    }
    foreach ($name in @('WdWorkerLanes.ps1', 'start-wd-worker-lane.ps1')) {
        [void](Read-WdWorkerPinnedBytes -BundleRoot $BundleRoot -Deployment $deployment -RelativeName $name)
    }
    $config = ConvertFrom-WdWorkerJsonBytes -Bytes (
        Read-WdWorkerPinnedBytes -BundleRoot $BundleRoot -Deployment $deployment -RelativeName 'wd-worker-lanes.json'
    )
    $fleet = ConvertFrom-WdWorkerJsonBytes -Bytes (
        Read-WdWorkerPinnedBytes -BundleRoot $BundleRoot -Deployment $deployment -RelativeName 'wd-fleet.json'
    )

    $enabled = $config.PSObject.Properties['enabled']
    if (
        [string]$config.schema -cne 'wd.worker-lanes.v1' -or
        $null -eq $enabled -or $enabled.Value -isnot [bool]
    ) {
        throw 'unsupported worker lane configuration'
    }
    $fleetAgents = @($fleet.lanes | ForEach-Object { [string]$_.agent })
    $lanes = @($config.lanes)
    if ($lanes.Count -eq 0) {
        throw 'worker lane configuration names no lane'
    }
    $seen = @{}
    foreach ($lane in $lanes) {
        $agent = [string]$lane.agent
        if ($agent -cnotmatch '^[a-z][a-z0-9-]{1,32}$' -or $seen.ContainsKey($agent)) {
            throw "worker lane configuration has a malformed or repeated lane name: $agent"
        }
        $seen[$agent] = $true
        if ($fleetAgents -ccontains $agent) {
            throw "worker lane name belongs to a fleet lane: $agent"
        }
        $worktree = [string]$lane.worktree
        if (
            [string]$lane.agent_uuid -cnotmatch
                '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' -or
            [string]$lane.role -cne 'worker' -or
            [string]$lane.start -cne 'launcher' -or
            [string]$lane.cli -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$' -or
            [string]$lane.role_file -cne ('wd-worker-role-{0}.md' -f $agent) -or
            -not ($worktree -cmatch '^[A-Za-z]:[\\/]' -or [IO.Path]::IsPathRooted($worktree)) -or
            @($worktree -split '[\\/]')[-1] -cne $agent
        ) {
            throw "worker lane configuration is malformed for $agent"
        }
        foreach ($variable in @($lane.environment.PSObject.Properties)) {
            if (
                [string]$variable.Name -cnotmatch '^[A-Z][A-Z0-9_]{1,63}$' -or
                [string]$variable.Name -cmatch '^(AGENT_BRIDGE_|WD_|GIT_)' -or
                $variable.Value -isnot [string]
            ) {
                throw "worker lane configuration sets a refused variable for $agent"
            }
        }
        foreach ($argument in @($lane.arguments)) {
            # Windows PowerShell 5.1 does not escape a double quote for a native program, drops
            # an empty argument, and lets a final backslash swallow the closing quote.
            if (
                $argument -isnot [string] -or $argument.Length -eq 0 -or
                $argument.Contains('"') -or $argument.EndsWith('\')
            ) {
                throw "worker lane configuration has a refused program argument for $agent"
            }
        }
    }

    return [pscustomobject]@{
        root          = $BundleRoot
        manifest_hash = $ExpectedManifestHash.ToUpperInvariant()
        deployment    = $deployment
        fleet         = $fleet
        enabled       = [bool]$enabled.Value
        lanes         = $lanes
    }
}

