#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $HostConfigPath,
    [switch] $DryRun
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

if (-not $DryRun) {
    throw 'Pass -DryRun to check the Windows host layout and local staging inputs.'
}
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'Host setup preflight requires Windows.'
}

. (Join-Path $PSScriptRoot 'WdHostPaths.ps1')

$fleetName = 'wd-fleet.json'
$supervisorName = 'wd_supervisor_loop.json'
$source = @{
    FleetBytes = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot $fleetName))
    SupervisorBytes = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot $supervisorName))
}
$layout = ConvertTo-WdHostBundleFiles @source -HostConfigPath $HostConfigPath
if ($null -eq $layout.ConfigSha256) {
    throw 'The explicit host configuration file is missing.'
}

$paths = $layout.Paths
$gitDirectory = Join-Path $paths['primary_repo_root'] '.git'
Assert-WdHostLocalPath -Path $gitDirectory -Field 'primary Git directory' -PersistentRoot
$gitHeadPath = Join-Path $gitDirectory 'HEAD'
Assert-WdHostLocalPath -Path $gitHeadPath -Field 'primary Git HEAD'

foreach ($field in @('git_executable', 'bridge_python_executable')) {
    if ([IO.Path]::GetExtension($paths[$field]) -ine '.exe') {
        throw "Host setup requires a .exe path for '$field'."
    }
}

$requiredFiles = [ordered]@{
    primary_repo_git_head = $gitHeadPath
    git_executable = $paths['git_executable']
    bridge_python_executable = $paths['bridge_python_executable']
    codex_config_path = $paths['codex_config_path']
}
$checks = @(
    foreach ($field in $requiredFiles.Keys) {
        $path = $requiredFiles[$field]
        [pscustomobject]@{
            field = $field
            path = $path
            status = if (Test-Path -LiteralPath $path -PathType Leaf -ErrorAction Stop) { 'present' } else { 'missing' }
        }
    }
    foreach ($field in @('machine_root', 'bundle_store', 'bridge_runtime_root', 'handshake_root', 'lane_worktrees_root')) {
        $path = $paths[$field]
        [pscustomobject]@{
            field = $field
            path = $path
            status = if (Test-Path -LiteralPath $path -PathType Container -ErrorAction Stop) { 'present' } else { 'planned' }
        }
    }
)

$sourceTemplates = [ordered]@{}
$sourceTemplates[$fleetName] = $source.FleetBytes
$sourceTemplates[$supervisorName] = $source.SupervisorBytes
$renderedTemplates = @{}
$renderedTemplates[$fleetName] = $layout.FleetBytes
$renderedTemplates[$supervisorName] = $layout.SupervisorBytes
$sha256 = [Security.Cryptography.SHA256]::Create()
try {
    $templates = @(foreach ($name in $sourceTemplates.Keys) {
        $sourceHash = [BitConverter]::ToString($sha256.ComputeHash($sourceTemplates[$name])).Replace('-', '').ToLowerInvariant()
        $renderedHash = [BitConverter]::ToString($sha256.ComputeHash($renderedTemplates[$name])).Replace('-', '').ToLowerInvariant()
        [pscustomobject]@{
            file = $name
            source_sha256 = $sourceHash
            rendered_sha256 = $renderedHash
            changed = $sourceHash -cne $renderedHash
        }
    })
} finally {
    $sha256.Dispose()
}

$missingInputs = @($checks | Where-Object { $_.status -ceq 'missing' })
[pscustomobject]@{
    schema = 'wd.host-setup-preflight.v1'
    scope = 'layout_and_local_staging_inputs'
    mode = 'dry_run'
    status = if ($missingInputs.Count -eq 0) { 'ok' } else { 'missing_inputs' }
    host_config_sha256 = $layout.ConfigSha256
    checks = $checks
    templates = $templates
} | ConvertTo-Json -Depth 6

if ($missingInputs.Count -gt 0) { exit 1 }
