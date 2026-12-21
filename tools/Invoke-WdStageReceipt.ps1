#requires -Version 5.1
<#
.SYNOPSIS
    Offline disposable StageOnly measurement and evidence validator.

.DESCRIPTION
    The caller must supply a private offline scratch directory. The check is
    not an ACL assurance. It refuses a colon after the drive, a reserved path
    part on the input and on the resolved final path, a short name, and a
    reparse point on the path or a parent. With -Measure it first hashes the caller-supplied interpreter pin
    and each pinned binary: three Pythons, System32 Windows PowerShell, an
    absolute pwsh, and the signer. A mismatch stops before any directory is
    created and before the deploy script starts. It then requires a clean
    exact source HEAD, a deploy script inside that repo, and a scratch path
    that does not exist yet under a private audit root whose parents are
    plain directories. Only then does it create that one new empty directory
    and run the pinned pwsh on Deploy-WdRebootBundle.ps1 -StageOnly into it.
    The deploy child has a bounded timeout. On expiry the process tree is
    killed and the result is StageOnly_timeout. The signer is then started
    with -E -s -B -m so it does not read the process environment or the user site. accepted
    means the measured bytes are self-consistent. It is not an identity and
    not authority for a gate. Without -Measure it only validates a receipt
    that is already on disk. It does not accept an arbitrary stage command
    and does not set a module search path.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ScratchRoot,
    [Parameter(Mandatory)][string]$PayloadPath,
    [string]$Python = "python",
    [string]$OutPath = "",
    [ValidateRange(1, 900)]
    [int]$DeployTimeoutSeconds = 900,
    [switch]$Measure
)

$ErrorActionPreference = "Stop"

function Test-NoShortName([string]$Text) {
    if ($Text.Contains("~")) { throw "scratch_refused" }
}

function Test-NoExtraColon([string]$Text) {
    if ($Text.Replace("/", "\").IndexOf(":", 2) -ge 0) { throw "scratch_refused" }
}

function Test-PlainExistingChain([string]$Start) {
    $current = $Start
    while ($true) {
        try {
            $exists = [System.IO.Directory]::Exists($current) -or [System.IO.File]::Exists($current)
            if ($exists) {
                $attrs = [System.IO.File]::GetAttributes($current)
                if ($attrs -band [System.IO.FileAttributes]::ReparsePoint) { throw "scratch_refused" }
            }
        } catch [System.Management.Automation.RuntimeException] {
            if ($_.Exception.Message -eq "scratch_refused") { throw }
            throw "scratch_refused"
        } catch {
            throw "scratch_refused"
        }
        $trimmed = $current.TrimEnd("\")
        $parent = [System.IO.Path]::GetDirectoryName($trimmed)
        if ([string]::IsNullOrEmpty($parent) -or $parent -eq $trimmed) { break }
        $current = $parent
    }
}

function Get-FinalScratchPath([string]$Full) {
    if (-not ([System.IO.Directory]::Exists($Full) -or [System.IO.File]::Exists($Full))) {
        return $Full
    }
    try {
        if ([System.IO.Directory]::Exists($Full)) {
            $info = New-Object System.IO.DirectoryInfo $Full
        } else {
            $info = New-Object System.IO.FileInfo $Full
        }
        $method = $info.GetType().GetMethod("ResolveLinkTarget", [type[]]@([bool]))
        if ($null -eq $method) { return $Full }
        $resolved = $info.ResolveLinkTarget($true)
        if ($null -eq $resolved) { return $Full }
        return [string]$resolved.FullName
    } catch {
        throw "scratch_refused"
    }
}

function Test-ReservedScratch([string]$Text) {
    Test-NoShortName $Text
    foreach ($part in ($Text.Replace("/", "\") -split "\\")) {
        if ([string]::IsNullOrEmpty($part)) { continue }
        $cleaned = $part.TrimEnd(" ", ".")
        if ([string]::IsNullOrEmpty($cleaned)) { continue }
        if ($cleaned.Contains("~")) { throw "scratch_refused" }
        $lower = $cleaned.ToLowerInvariant()
        if ($lower -eq ".agent-bridge" -or $lower -eq "wd-reboot-bundles") {
            throw "scratch_refused"
        }
    }
}

function Test-PrivateScratch([string]$Root) {
    Test-NoExtraColon $Root
    Test-ReservedScratch $Root
    $full = [System.IO.Path]::GetFullPath($Root)
    Test-NoExtraColon $full
    Test-ReservedScratch $full
    if (-not $full.StartsWith("C:\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "scratch_refused"
    }
    $final = Get-FinalScratchPath $full
    Test-NoExtraColon $final
    Test-ReservedScratch $final
    if (-not $final.StartsWith("C:\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "scratch_refused"
    }
    Test-PlainExistingChain $full
    Test-PlainExistingChain $final
    return $full
}

function Test-PlainDirectoryChain([string]$Start) {
    $current = [System.IO.Path]::GetFullPath($Start)
    while ($true) {
        if (-not [System.IO.Directory]::Exists($current)) { throw "scratch_refused" }
        $attrs = [System.IO.File]::GetAttributes($current)
        if ($attrs -band [System.IO.FileAttributes]::ReparsePoint) { throw "scratch_refused" }
        $parent = [System.IO.Path]::GetDirectoryName($current.TrimEnd("\"))
        if ([string]::IsNullOrEmpty($parent) -or $parent -eq $current) { break }
        $current = $parent
    }
}

function Test-NewAuditScratch([string]$Root, [string]$Repo) {
    $full = Test-PrivateScratch $Root
    $parent = [System.IO.Path]::GetDirectoryName($full)
    if (-not $parent) { throw "scratch_refused" }
    $parentFull = [System.IO.Path]::GetFullPath($parent)
    Test-ReservedScratch $parentFull
    $lowerParent = $parentFull.ToLowerInvariant()
    $underAudit = $lowerParent.EndsWith("\.codex-audit") -or $lowerParent.Contains("\.codex-audit\")
    if (-not $underAudit) { throw "scratch_refused" }
    if (-not (Test-Path -LiteralPath $parentFull -PathType Container)) { throw "scratch_refused" }
    Test-PlainDirectoryChain $parentFull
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
    if ($Path.Contains("..") -or $Path.Contains("~")) { return $false }
    if (-not [System.IO.Path]::IsPathRooted($Path)) { return $false }
    try {
        $full = [System.IO.Path]::GetFullPath($Path)
        if ($full.Contains("~")) { return $false }
        if (-not [System.IO.File]::Exists($full)) { return $false }
        $attrs = [System.IO.File]::GetAttributes($full)
    } catch {
        return $false
    }
    if ($attrs -band [System.IO.FileAttributes]::Directory) { return $false }
    if ($attrs -band [System.IO.FileAttributes]::ReparsePoint) { return $false }
    return $true
}

function Test-ExactNames($Object, [string[]]$Required) {
    if ($null -eq $Object) { return $false }
    $names = @($Object.PSObject.Properties.Name)
    if ($names.Count -ne $Required.Count) { return $false }
    foreach ($name in $Required) {
        if ($names -notcontains $name) { return $false }
    }
    return $true
}

function Get-PinnedFile($Entry) {
    if (-not (Test-ExactNames $Entry @("path", "sha256"))) { throw "version_unverified" }
    $digest = ([string]$Entry.sha256).ToLowerInvariant()
    if ($digest -notmatch '^[0-9a-f]{64}$') { throw "version_unverified" }
    $binary = [string]$Entry.path
    if (-not (Test-PlainFile $binary)) { throw "version_unverified" }
    $binaryFull = [System.IO.Path]::GetFullPath($binary)
    $fileHash = (Get-FileHash -LiteralPath $binaryFull -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($fileHash -cne $digest) { throw "version_unverified" }
    return $binaryFull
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
    if (-not (Test-ExactNames $doc @("schema", "interpreters", "shells", "signer"))) {
        throw "version_unverified"
    }
    if (-not (Test-ExactNames $doc.interpreters @("python-3.11", "python-3.12", "python-3.13"))) {
        throw "version_unverified"
    }
    if (-not (Test-ExactNames $doc.shells @("powershell-5.1", "powershell-7"))) {
        throw "version_unverified"
    }
    foreach ($name in @("python-3.11", "python-3.12", "python-3.13")) {
        [void](Get-PinnedFile $doc.interpreters.PSObject.Properties[$name].Value)
    }
    $windowsPowerShell = Get-PinnedFile $doc.shells.PSObject.Properties["powershell-5.1"].Value
    $suffix = "\System32\WindowsPowerShell\v1.0\powershell.exe"
    if (-not $windowsPowerShell.EndsWith($suffix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "version_unverified"
    }
    $pwsh = Get-PinnedFile $doc.shells.PSObject.Properties["powershell-7"].Value
    $signer = Get-PinnedFile $doc.signer
    return @{ Signer = $signer; Pwsh = $pwsh }
}

function Test-SamePath([string]$Left, [string]$Right) {
    if ([string]::IsNullOrWhiteSpace($Left) -or [string]::IsNullOrWhiteSpace($Right)) { return $false }
    $leftFull = [System.IO.Path]::GetFullPath($Left)
    $rightFull = [System.IO.Path]::GetFullPath($Right)
    return $leftFull.Equals($rightFull, [System.StringComparison]::OrdinalIgnoreCase)
}

function New-ExclusiveDirectory([string]$Path) {
    if (-not ("WdStageNative" -as [type])) {
        $source = "using System; using System.Runtime.InteropServices; " +
            "public static class WdStageNative { " +
            "[DllImport(`"kernel32.dll`", CharSet = CharSet.Unicode, SetLastError = true)] " +
            "public static extern bool CreateDirectory(string lpPathName, IntPtr lpSecurityAttributes); }"
        Add-Type -TypeDefinition $source
    }
    $created = [WdStageNative]::CreateDirectory($Path, [IntPtr]::Zero)
    if (-not $created) { throw "scratch_refused" }
    $entries = [System.IO.Directory]::GetFileSystemEntries($Path)
    if ($entries.Length -ne 0) { throw "scratch_refused" }
    $attrs = [System.IO.File]::GetAttributes($Path)
    if ($attrs -band [System.IO.FileAttributes]::ReparsePoint) { throw "scratch_refused" }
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

function Stop-StageProcessTree([System.Diagnostics.Process]$Process) {
    $taskkill = Join-Path $env:SystemRoot "System32\taskkill.exe"
    if (Test-Path -LiteralPath $taskkill -PathType Leaf) {
        & $taskkill /F /T /PID $Process.Id | Out-Null
    } else {
        try { $Process.Kill() } catch { }
    }
    try { [void]$Process.WaitForExit(10000) } catch { }
}

$scratch = Test-PrivateScratch $ScratchRoot
$repo = Split-Path $PSScriptRoot -Parent
$payload = Get-Content -LiteralPath $PayloadPath -Raw -Encoding UTF8
$payloadObject = $payload | ConvertFrom-Json
$payloadObject | Add-Member -NotePropertyName scratch_root -NotePropertyValue $scratch -Force
if ($OutPath) {
    $payloadObject | Add-Member -NotePropertyName output_path -NotePropertyValue $OutPath -Force
}
$stagePwsh = $null
if ($Measure) {
    if ($payloadObject.live_deploy -eq $true -or $payloadObject.allow_live_deploy -eq $true) {
        throw "live_refused"
    }
    $pinned = Test-InterpreterPin $payloadObject
    if ($Python -eq "python") {
        $Python = $pinned.Signer
    } elseif (-not (Test-SamePath $Python $pinned.Signer)) {
        throw "signer_unpinned"
    }
    $stagePwsh = $pinned.Pwsh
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
    if ($probe.PSObject.Properties.Match("ArgumentList").Count -eq 0) { throw "argument_list_unavailable" }
    New-ExclusiveDirectory $scratch
    $machine = Join-Path $scratch "stage-machine"
    $store = Join-Path $machine "bundles"
    [void][System.IO.Directory]::CreateDirectory($machine)
    [void][System.IO.Directory]::CreateDirectory($store)
    $outLog = Join-Path $machine "out.txt"
    $errLog = Join-Path $machine "err.txt"
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo.FileName = $stagePwsh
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
    $deadline = [DateTime]::UtcNow.AddSeconds($DeployTimeoutSeconds)
    while (-not $proc.HasExited) {
        if ([DateTime]::UtcNow -ge $deadline) {
            Stop-StageProcessTree $proc
            throw "StageOnly_timeout"
        }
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
$moduleArgs = @("-E", "-s", "-B", "-m", "tools.wd_stage_receipt")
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
