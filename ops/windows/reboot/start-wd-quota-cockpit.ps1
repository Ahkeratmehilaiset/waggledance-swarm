# Local display only. Never install a second collector or reset the operator's phase.
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidatePattern('^[0-9a-fA-F]{64}$')] [string] $ExpectedManifestHash,
    [Parameter(Mandatory)] [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')] [string] $RunId,
    [switch] $CheckOnly
)
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if ([Security.Principal.WindowsPrincipal]::new($identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Quota cockpit requires a non-elevated session'
}

function Open-QuotaInput([string] $Path, [string] $Digest) {
    if ((Get-Item -LiteralPath $Path).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Unexpected link: $Path"
    }
    $stream = [IO.File]::Open($Path, 'Open', 'Read', 'Read')
    try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $actual = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
        finally { $sha.Dispose() }
        if ($actual -ine $Digest) {
            throw "Quota input hash mismatch: $Path"
        }
        return $stream
    }
    catch { $stream.Dispose(); throw }
}

$mutex = [Threading.Mutex]::new($false, 'Local\WdQuotaCockpit-' + $identity.User.Value)
$owned = $false
$locks = @()
try {
    try { $owned = $mutex.WaitOne(0) }
    catch [Threading.AbandonedMutexException] { $owned = $true }
    if (!$owned) { Write-Host 'Quota cockpit already running.'; return }
    $manifestPath = Join-Path $PSScriptRoot 'deployment-manifest.json'
    $locks += Open-QuotaInput $manifestPath $ExpectedManifestHash
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $locks += Open-QuotaInput $PSCommandPath $manifest.files.'start-wd-quota-cockpit.ps1'
    $fleetPath = Join-Path $PSScriptRoot 'wd-fleet.json'
    $locks += Open-QuotaInput $fleetPath $manifest.files.'wd-fleet.json'
    $fleet = Get-Content -LiteralPath $fleetPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $handshakes = Join-Path $fleet.handshake_root $RunId
    if (!(Test-Path -LiteralPath $handshakes -PathType Container)) { throw 'Missing fleet handshakes' }

    $python = $manifest.bridge_code_package.python_executable
    $locks += Open-QuotaInput $python $manifest.bridge_code_package.python_executable_sha256
    $cockpit = Join-Path $HOME 'Downloads\wd-quota-cockpit\wd_quota_cockpit.py'
    $locks += Open-QuotaInput $cockpit '091527A709412D4C40D30E1658A53D12B0449203D471A26931EFEFA5C4E60A65'
    # Also respect a manually opened watch outside the mutex.
    foreach ($process in Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'") {
        if ([string]::IsNullOrWhiteSpace($process.CommandLine)) {
            throw 'Cannot exclude a manual quota watch: unreadable Python command line.'
        }
        if ($process.CommandLine -match [regex]::Escape($cockpit) -and $process.CommandLine -match '\s--watch(?:\s|=)') {
            Write-Host 'Quota cockpit already running (manual watch).'
            return
        }
    }
    if ($CheckOnly) { return $true }
    & $python -I -B -X utf8 $cockpit --watch 30 --horizon-mins 60 --no-auto-phase --export-report --handshakes $handshakes
    if ($LASTEXITCODE -ne 0) { throw "Quota cockpit exited with code $LASTEXITCODE" }
}
finally {
    foreach ($stream in $locks) { $stream.Dispose() }
    if ($owned) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
