#requires -Version 5.1
<#
.SYNOPSIS
    Offline disposable StageOnly measurement and evidence validator.

.DESCRIPTION
    Checks that the scratch directory is a private C: path. With -Measure it
    first hashes the caller-supplied interpreter pin and each pinned binary.
    A mismatch stops before any directory is created and before the deploy
    script starts. It then requires a clean exact source HEAD, a deploy script
    inside that repo, and a scratch path that does not exist yet under a
    private audit root. Only then does it create the scratch and run
    Deploy-WdRebootBundle.ps1 -StageOnly into it, using the same switches as
    the zstageH rehearsal. It then asks tools.wd_stage_receipt --execute to
    sign the measured r5 receipt and validate it. Without -Measure it only
    validates a receipt that is already on disk. It does not accept an
    arbitrary stage command and does not set a module search path.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ScratchRoot,
    [Parameter(Mandatory)][string]$PayloadPath,
    [string]$Python = "python",
    [string]$OutPath = "",
    [switch]$Measure
)

$ErrorActionPreference = "Stop"

function Test-PrivateScratch([string]$Root) {
    $full = [System.IO.Path]::GetFullPath($Root)
    if (-not $full.StartsWith("C:\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "scratch_refused"
    }
    $lowered = $full.ToLowerInvariant()
    foreach ($part in @("wd-reboot-bundles", "\.agent-bridge\")) {
        if ($lowered.Contains($part)) { throw "scratch_refused" }
    }
    return $full
}

function Test-NewAuditScratch([string]$Root, [string]$Repo) {
    $full = [System.IO.Path]::GetFullPath($Root)
    if (-not $full.StartsWith("C:\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "scratch_refused"
    }
    $parent = [System.IO.Path]::GetDirectoryName($full)
    if (-not $parent) { throw "scratch_refused" }
    $parentFull = [System.IO.Path]::GetFullPath($parent)
    $lowerParent = $parentFull.ToLowerInvariant()
    $lowerFull = $full.ToLowerInvariant()
    $underAudit = $lowerParent.EndsWith("\.codex-audit") -or $lowerParent.Contains("\.codex-audit\")
    if (-not $underAudit) { throw "scratch_refused" }
    foreach ($part in @("wd-reboot-bundles", "\.agent-bridge\")) {
        if ($lowerFull.Contains($part) -or $lowerParent.Contains($part)) { throw "scratch_refused" }
    }
    if (-not (Test-Path -LiteralPath $parentFull -PathType Container)) { throw "scratch_refused" }
    if (Test-Path -LiteralPath $full) { throw "scratch_refused" }
    $repoFull = [System.IO.Path]::GetFullPath($Repo).TrimEnd("\")
    $scratchNorm = $full.TrimEnd("\")
    if ($scratchNorm.Equals($repoFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "scratch_refused"
    }
    if ($scratchNorm.StartsWith($repoFull + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "scratch_refused"
    }
    if ($repoFull.StartsWith($scratchNorm + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "scratch_refused"
    }
    return $full
}

function Test-PlainFile([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    if ($Path.Contains("..")) { return $false }
    if (-not [System.IO.Path]::IsPathRooted($Path)) { return $false }
    try {
        $full = [System.IO.Path]::GetFullPath($Path)
        if (-not [System.IO.File]::Exists($full)) { return $false }
        $attrs = [System.IO.File]::GetAttributes($full)
    } catch {
        return $false
    }
    if ($attrs -band [System.IO.FileAttributes]::Directory) { return $false }
    if ($attrs -band [System.IO.FileAttributes]::ReparsePoint) { return $false }
    return $true
}

function Test-InterpreterPin($Payload) {
    $pinPath = [string]$Payload.interpreter_pin_path
    $expected = ([string]$Payload.interpreter_pin_sha256).ToLowerInvariant()
    if ($expected -notmatch '^[0-9a-f]{64}$') { throw "version_unverified" }
    if (-not (Test-PlainFile $pinPath)) { throw "version_unverified" }
    $pinFull = [System.IO.Path]::GetFullPath($pinPath)
    $pinHash = (Get-FileHash -LiteralPath $pinFull -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($pinHash -cne $expected) { throw "version_unverified" }
    $doc = Get-Content -LiteralPath $pinFull -Raw -Encoding UTF8 | ConvertFrom-Json
    if ([string]$doc.schema -ne "wd.stage-interpreter-pin.v1") { throw "version_unverified" }
    if ($null -eq $doc.interpreters) { throw "version_unverified" }
    $names = @($doc.interpreters.PSObject.Properties.Name)
    $required = @("python-3.11", "python-3.12", "python-3.13")
    if ($names.Count -ne $required.Count) { throw "version_unverified" }
    foreach ($name in $required) {
        if ($names -notcontains $name) { throw "version_unverified" }
        $entry = $doc.interpreters.PSObject.Properties[$name].Value
        $digest = ([string]$entry.sha256).ToLowerInvariant()
        if ($digest -notmatch '^[0-9a-f]{64}$') { throw "version_unverified" }
        $binary = [string]$entry.path
        if (-not (Test-PlainFile $binary)) { throw "version_unverified" }
        $binaryFull = [System.IO.Path]::GetFullPath($binary)
        $fileHash = (Get-FileHash -LiteralPath $binaryFull -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($fileHash -cne $digest) { throw "version_unverified" }
    }
}

function Assert-CleanExactHead([string]$Repo, [string]$Expected) {
    $headText = & git -C $Repo rev-parse "HEAD"
    if ($LASTEXITCODE -ne 0 -or -not $headText) { throw "git_unverified" }
    $head = (@($headText) -join "").Trim()
    if ($head -cne $Expected.Trim()) { throw "git_unverified" }
    $porcelain = & git -C $Repo status --porcelain
    if ($LASTEXITCODE -ne 0) { throw "git_unverified" }
    if (-not [string]::IsNullOrEmpty($porcelain)) { throw "git_unverified" }
}

$scratch = Test-PrivateScratch $ScratchRoot
$repo = Split-Path $PSScriptRoot -Parent
$payload = Get-Content -LiteralPath $PayloadPath -Raw -Encoding UTF8
$payloadObject = $payload | ConvertFrom-Json
$payloadObject | Add-Member -NotePropertyName scratch_root -NotePropertyValue $scratch -Force
if ($OutPath) {
    $payloadObject | Add-Member -NotePropertyName output_path -NotePropertyValue $OutPath -Force
}
if ($Measure) {
    if ($payloadObject.live_deploy -eq $true -or $payloadObject.allow_live_deploy -eq $true) {
        throw "live_refused"
    }
    Test-InterpreterPin $payloadObject
    $measuredRepo = [string]$payloadObject.repo
    $expectedHead = [string]$payloadObject.expected_head
    if (-not $measuredRepo -or -not $expectedHead) { throw "git_unverified" }
    $scratch = Test-NewAuditScratch $ScratchRoot $measuredRepo
    $repoFull = [System.IO.Path]::GetFullPath($measuredRepo).TrimEnd("\")
    $deploy = Join-Path $measuredRepo "ops\windows\reboot\Deploy-WdRebootBundle.ps1"
    $deployFull = [System.IO.Path]::GetFullPath($deploy)
    if (-not $deployFull.StartsWith($repoFull + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "scope_missing"
    }
    if (-not (Test-Path -LiteralPath $deployFull -PathType Leaf)) { throw "scope_missing" }
    Assert-CleanExactHead $repoFull $expectedHead
    $mem = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory
    $free = [int64]$mem.AvailableBytes
    $commitFree = [int64]$mem.CommitLimit - [int64]$mem.CommittedBytes
    if ($free -lt 3GB -or $commitFree -lt 3GB) { throw "low memory" }
    $probe = New-Object System.Diagnostics.ProcessStartInfo
    if ($probe.PSObject.Properties.Match("ArgumentList").Count -eq 0) { throw "scratch_refused" }
    [void][System.IO.Directory]::CreateDirectory($scratch)
    $machine = Join-Path $scratch "stage-machine"
    $store = Join-Path $machine "bundles"
    [void][System.IO.Directory]::CreateDirectory($machine)
    [void][System.IO.Directory]::CreateDirectory($store)
    $outLog = Join-Path $machine "out.txt"
    $errLog = Join-Path $machine "err.txt"
    $stageExe = if ($PSVersionTable.PSVersion.Major -ge 7) { "pwsh.exe" } else { "powershell.exe" }
    $stageExePath = (Get-Command -Name $stageExe -CommandType Application | Select-Object -First 1).Source
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo.FileName = $stageExePath
    $proc.StartInfo.UseShellExecute = $false
    $proc.StartInfo.CreateNoWindow = $true
    $proc.StartInfo.WorkingDirectory = $machine
    $proc.StartInfo.RedirectStandardOutput = $true
    $proc.StartInfo.RedirectStandardError = $true
    foreach ($arg in @(
        "-NoProfile", "-NonInteractive", "-File", $deployFull,
        "-StageOnly", "-MachineRoot", $machine, "-BundleStore", $store,
        "-SkipTaskRegistration", "-SkipGrokResolve"
    )) {
        [void]$proc.StartInfo.ArgumentList.Add($arg)
    }
    [void]$proc.Start()
    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    $peak = [int64]0
    while (-not $proc.HasExited) {
        $proc.Refresh()
        if ($proc.PeakWorkingSet64 -gt $peak) { $peak = [int64]$proc.PeakWorkingSet64 }
        Start-Sleep -Milliseconds 50
    }
    $proc.WaitForExit()
    try {
        $proc.Refresh()
        if ($proc.PeakWorkingSet64 -gt $peak) { $peak = [int64]$proc.PeakWorkingSet64 }
    } catch {
        if ($peak -le 0) { throw "StageOnly" }
    }
    $stdout = $stdoutTask.Result
    $stderr = $stderrTask.Result
    [System.IO.File]::WriteAllText($outLog, [string]$stdout)
    [System.IO.File]::WriteAllText($errLog, [string]$stderr)
    if ($proc.ExitCode -or $peak -le 0) { throw "StageOnly" }
    $staged = Join-Path $store $expectedHead.Trim()
    Copy-Item -LiteralPath (Join-Path $staged "deployment-manifest.json") -Destination (Join-Path $scratch "deployment-manifest.json")
    Copy-Item -LiteralPath (Join-Path $staged "start-wd-all.ps1") -Destination (Join-Path $scratch "start-wd-all.ps1")
    $stagedExternal = Join-Path $staged "external.bin"
    if (Test-Path -LiteralPath $stagedExternal -PathType Leaf) {
        Copy-Item -LiteralPath $stagedExternal -Destination (Join-Path $scratch "external.bin")
    } else {
        $cockpitText = Get-Content -LiteralPath (Join-Path $staged "start-wd-quota-cockpit.ps1") -Raw
        $pinMatch = [regex]::Match([string]$cockpitText, "Open-QuotaInput .* '([A-F0-9]{64})'")
        if (-not $pinMatch.Success) { throw "external pin" }
        $external = Join-Path $HOME "Downloads\wd-quota-cockpit\wd_quota_cockpit_live.py"
        if ((Get-FileHash -LiteralPath $external -Algorithm SHA256).Hash -cne $pinMatch.Groups[1].Value) {
            throw "external pin"
        }
        Copy-Item -LiteralPath $external -Destination (Join-Path $scratch "external.bin")
    }
    $payloadObject | Add-Member -NotePropertyName free_ram_bytes -NotePropertyValue $free -Force
    $payloadObject | Add-Member -NotePropertyName commit_available_bytes -NotePropertyValue $commitFree -Force
    $payloadObject | Add-Member -NotePropertyName peak_working_set_bytes -NotePropertyValue $peak -Force
}
$encoded = $payloadObject | ConvertTo-Json -Depth 30 -Compress
$moduleArgs = @("-B", "-m", "tools.wd_stage_receipt")
if ($Measure) { $moduleArgs += "--execute" }
Push-Location $repo
try {
    $result = $encoded | & $Python @moduleArgs
    $exitCode = $LASTEXITCODE
}
finally {
    Pop-Location
}
if ($exitCode -ne 0) { exit $exitCode }
Write-Output $result
$parsed = $result | ConvertFrom-Json
if ($parsed.accepted -eq $true) { exit 0 }
exit 2
