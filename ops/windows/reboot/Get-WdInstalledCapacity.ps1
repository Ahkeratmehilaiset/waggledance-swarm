#requires -Version 5.1
<# Public capacity command. The observer publishes a single pointer to an immutable reader. #>
[CmdletBinding()]
param(
    [string]$InstallRoot='C:\Python\wd-capacity-observer',
    [switch]$Summary,
    [switch]$Attribution,
    [ValidateSet('Lanes','FillReset')][string]$View,
    [string]$Agent,
    [switch]$Json
)
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
function Assert-InstalledCapacityPath([string]$Path,[string]$Root) {
    $full=[IO.Path]::GetFullPath($Path)
    if(-not $full.StartsWith($Root+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Invalid observer path'}
    for($part=$full; $part; $part=Split-Path $part -Parent){
        if([IO.File]::GetAttributes($part) -band [IO.FileAttributes]::ReparsePoint){throw 'Observer reparse point'}
    }
    return $full
}
function Get-InstalledCapacityHash($Stream) {
    $sha=[Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($Stream)).Replace('-','') }
    finally { $sha.Dispose(); $Stream.Position=0 }
}
function Read-InstalledCapacityJson($Stream) {
    if($Stream.Length -gt 2097152){throw 'Oversize observer metadata'}
    $text=[IO.StreamReader]::new($Stream,[Text.Encoding]::UTF8,$true,4096,$true)
    try { return ($text.ReadToEnd() | ConvertFrom-Json) } finally { $text.Dispose() }
}
$pointer=$null
$manifest=$null
$reader=$null
try {
    $root=[IO.Path]::GetFullPath($InstallRoot).TrimEnd('\','/')
    if(-not $root.StartsWith('C:\',[StringComparison]::OrdinalIgnoreCase)){throw 'Invalid observer root'}
    $pointer=[IO.File]::OpenRead((Assert-InstalledCapacityPath (Join-Path $root 'current.json') $root))
    $p=Read-InstalledCapacityJson $pointer
    if($p.mode -cne 'metadata_only' -or $p.source_commit -cnotmatch '^[a-f0-9]{40}$' -or
        $p.manifest_sha256 -cnotmatch '^[A-Fa-f0-9]{64}$'){throw 'Invalid observer pointer'}
    $manifestPath=Assert-InstalledCapacityPath $p.manifest $root
    $manifest=[IO.File]::OpenRead($manifestPath)
    if((Get-InstalledCapacityHash $manifest) -ine $p.manifest_sha256){throw 'Observer manifest changed'}
    $m=Read-InstalledCapacityJson $manifest
    if($m.schema -cne 'wd.capacity-observer-install.v1' -or $m.execution_mode -cne 'metadata_only' -or
        $m.source_commit -cne $p.source_commit){throw 'Invalid observer manifest'}
    # Older immutable readers cannot bind FillReset. Check the release's
    # feature file before forwarding it and leave their existing views usable.
    if($View -eq 'FillReset' -and -not $m.files.PSObject.Properties['tools\wd_capacity_pacing.py']){
        throw 'Fill and reset view is unavailable in this release'
    }
    $relative='ops\windows\reboot\Get-WdCapacityStatus.ps1'
    $release=Split-Path $manifestPath -Parent
    $entry=Assert-InstalledCapacityPath (Join-Path $release $relative) $release
    $reader=[IO.File]::OpenRead($entry)
    if((Get-InstalledCapacityHash $reader) -ine $m.files.$relative){throw 'Observer reader changed'}
    # Keep both the pointer and the verified script open, including the release
    # reader's own independent verification. An update waits for active reads.
    & $entry @PSBoundParameters
    if(Test-Path variable:LASTEXITCODE){exit $LASTEXITCODE}
} catch {
    [ordered]@{schema='wd.capacity-status.v1';state='unknown';reason='unverified_capacity_locator';observed_at=[datetime]::UtcNow.ToString('o');execution_allowed=$false;
        observations=@();source_verified=$false}|ConvertTo-Json -Depth 4
    exit 2
} finally {
    if($reader){$reader.Dispose()}
    if($manifest){$manifest.Dispose()}
    if($pointer){$pointer.Dispose()}
}
