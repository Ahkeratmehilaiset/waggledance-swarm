#requires -Version 5.1
<#
.SYNOPSIS
Install a hash-pinned, Limited, metadata-only capacity observer.
.DESCRIPTION
Default is a plan. -Apply registers a minute task and logon trigger;
the collector admits at most one provider request per five minutes.
The task starts through the hash-pinned GUI-subsystem wd_silent_launch.exe
when it is present, because a console host started by an Interactive task
opens a window before -WindowStyle Hidden can take effect: once a minute.
This does not change the bridge supervisor, models, terminals or Grok budget.
The source tree must be clean; required CI/review gates are the caller's duty.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PythonExecutable,
    [Parameter(Mandatory)][string]$CodexExecutable,
    [string]$AgyExecutable,
    [string]$GrokExecutable,
    [string]$InstallRoot = 'C:\Python\wd-capacity-observer',
    [switch]$Apply,
    [switch]$Update,
    [string]$SilentLauncher = 'C:\Python\wd_silent_launch.exe',
    [string]$SilentLauncherSha256 = '4CD4FBED01E3EAD1C999493212F7499137C0937F597BDD5172C0EFEEDA3F509F'
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
# Keep this bootstrap guard local: no unverified helper executes before pin checks.
function Assert-CapacityPath([string]$Path,[string]$Root) {
    $full=[IO.Path]::GetFullPath($Path)
    $boundary=[IO.Path]::GetFullPath($Root).TrimEnd('\','/')
    if(-not $full.Equals($boundary,[StringComparison]::OrdinalIgnoreCase) -and
       -not $full.StartsWith($boundary+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Path escaped observer root'}
    $walk=$full
    while($walk -and $walk.Length -ge $boundary.Length){
        try{$attributes=[IO.File]::GetAttributes($walk)}
        catch [IO.FileNotFoundException]{$attributes=0}
        catch [IO.DirectoryNotFoundException]{$attributes=0}
        if($attributes -band [IO.FileAttributes]::ReparsePoint){
            throw 'Observer path contains a reparse point'
        }
        $walk=Split-Path $walk -Parent
    }
    return $full
}
function Get-ObserverHash {
    param([Parameter(Mandatory)][string]$Path)
    $stream = [IO.File]::OpenRead($Path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
    finally { $sha.Dispose(); $stream.Dispose() }
}
function Publish-ObserverBytes([string]$Destination,[byte[]]$Bytes,[switch]$KeepPriorPointer) {
    # Stage in the same directory. Replace and Move are single NTFS namespace operations.
    $staged=Join-Path (Split-Path $Destination -Parent) ('.wd-capacity-'+[guid]::NewGuid().ToString('N')+'.tmp')
    $stream=[IO.File]::Open($staged,'CreateNew','Write','None')
    try {
        try { $stream.Write($Bytes,0,$Bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
        $wait=[Diagnostics.Stopwatch]::StartNew()
        while($true){
            try{
                if([IO.File]::Exists($Destination)){
                    if($KeepPriorPointer){
                        $backup=Join-Path (Split-Path $Destination -Parent) ('current-before-update-'+[guid]::NewGuid().ToString('N')+'.json')
                        [IO.File]::Replace($staged,$Destination,$backup)
                    }else{[IO.File]::Replace($staged,$Destination,[NullString]::Value)}
                }
                else{[IO.File]::Move($staged,$Destination)}
                return
            }catch [IO.IOException]{
                $win32=$_.Exception.GetBaseException().HResult -band 65535
                if($win32 -notin @(32,33) -or $wait.Elapsed.TotalSeconds -ge 15){throw}
                Start-Sleep -Milliseconds 100
            }
        }
    } finally { if([IO.File]::Exists($staged)){[IO.File]::Delete($staged)} }
}
$repo = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
[void](Assert-CapacityPath $repo ([IO.Path]::GetPathRoot($repo)))
$workerExecutables=[ordered]@{}
if($AgyExecutable){$workerExecutables['agy']=$AgyExecutable}
if($GrokExecutable){$workerExecutables['grok']=$GrokExecutable}
foreach ($path in (@($PythonExecutable, $CodexExecutable) + @($workerExecutables.Values))) {
    [void](Assert-CapacityPath $path ([IO.Path]::GetPathRoot($path)))
    if (-not [IO.Path]::IsPathRooted($path) -or [IO.Path]::GetExtension($path) -ine '.exe' -or
        -not (Test-Path -LiteralPath $path -PathType Leaf)) { throw 'Absolute native executable required' }
}
# The launcher may be absent, but its path is held to the same shape rules.
if (-not [IO.Path]::IsPathRooted($SilentLauncher) -or [IO.Path]::GetExtension($SilentLauncher) -ine '.exe') {
    throw 'Absolute silent launcher .exe path required'
}
[void](Assert-CapacityPath $SilentLauncher ([IO.Path]::GetPathRoot($SilentLauncher)))
$root = [IO.Path]::GetFullPath($InstallRoot)
if (-not $root.StartsWith('C:\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Persistent C: install required' }
[void](Assert-CapacityPath $root ([IO.Path]::GetPathRoot($root)))
[void](Assert-CapacityPath (Join-Path $root 'observations.sqlite') $root)
[void](Assert-CapacityPath (Join-Path $root 'current.json') $root)
$head = (& git -C $repo rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or (& git -C $repo status --porcelain --untracked-files=no)) {
    throw 'Observer requires a clean committed source tree'
}
$runtimeHelper='ops\windows\reboot\WdCapacityPythonRuntime.ps1'
. (Assert-CapacityPath (Join-Path $repo $runtimeHelper) $repo)
$runtimePlan=Get-WdCapacityPythonRuntimePlan -PythonExecutable $PythonExecutable
$codexHash = Get-ObserverHash $CodexExecutable
$releaseId = $head + '-' + $runtimePlan.Digest.Substring(0,12) + '-' + $codexHash.Substring(0,12)
$workerPins=[ordered]@{}
foreach($name in $workerExecutables.Keys){
    $workerPath=[IO.Path]::GetFullPath($workerExecutables[$name])
    $hash=Get-ObserverHash $workerPath
    $workerPins[$name]=$workerPath
    $workerPins[$name+'_sha256']=$hash
    $releaseId+='-'+$name+'-'+$hash.Substring(0,12)
}
$release = Join-Path $root $releaseId
[void](Assert-CapacityPath $release $root)
# bridge_capacity_attribution.py is imported by the collector on the opt-in
# --attribution path, so it must ship and be hashed or that path is inert.
# bridge_model_qualification.py ships hashed for provenance only; nothing in
# the observer runtime imports it and no runtime path is wired to it.
$files = @('tools\bridge_capacity_advisor.py', 'tools\bridge_capacity_collector.py',
           'tools\bridge_capacity_attribution.py', 'tools\bridge_model_qualification.py',
           'tools\bridge_capacity_recovery.py', 'ops\windows\reboot\Invoke-WdCapacityObserver.ps1',
           'ops\windows\reboot\Get-WdCapacityStatus.ps1','ops\windows\reboot\Get-WdInstalledCapacity.ps1',
           'tools\wd_capacity_lane_view.py', 'tools\wd_capacity_pool_map.py',
           'tools\wd_capacity_pacing.py', 'tools\lane_profile_catalog.py',
           'tools\wd_agy_capacity.py','tools\wd_grok_capacity.py','tools\wd_grok_billing_log.py',
           'ops\windows\reboot\wd-fleet.json','ops\windows\reboot\wd-worker-lanes.json',
           'ops\windows\reboot\wd-capacity-pools.json')
$files+=$runtimeHelper
$hashes = [ordered]@{}
foreach ($file in $files) { $hashes[$file] = (Get-ObserverHash (Assert-CapacityPath (Join-Path $repo $file) $repo)) }
$manifest = [ordered]@{schema='wd.capacity-observer-install.v1';source_commit=$head;files=$hashes;
    python=(Join-Path $release 'python\python.exe');python_sha256=$runtimePlan.Files['python.exe'];
    source_python=$PythonExecutable;python_runtime_files=$runtimePlan.Files;
    codex=$CodexExecutable;codex_sha256=$codexHash;
    store=(Join-Path $root 'observations.sqlite');execution_mode='metadata_only'}
foreach($key in $workerPins.Keys){$manifest[$key]=$workerPins[$key]}
$manifest.provider_fallbacks=[ordered]@{}
$manifest.worker_signers=[ordered]@{}
foreach($kind in (@('codex') + @($workerExecutables.Keys))){
    $manifest.provider_fallbacks[$kind]='provider-tools\'+$kind+'.exe'
    if($kind -in @('agy','grok')){
        $signature=Get-AuthenticodeSignature -LiteralPath $manifest[$kind]
        if($signature.Status -eq 'Valid' -and $signature.SignerCertificate){
            $manifest.worker_signers[$kind]=$signature.SignerCertificate.Thumbprint
        }
    }
}
if (-not $Apply) { $manifest | ConvertTo-Json -Depth 8; return }
$statusCommand=Join-Path (Split-Path $root -Parent) 'Get-WdCapacityStatus.ps1'
[void](Assert-CapacityPath $statusCommand ([IO.Path]::GetPathRoot($statusCommand)))
$gateway='ops\windows\reboot\Get-WdInstalledCapacity.ps1'
[void]([IO.Directory]::CreateDirectory($root))
$installLock=Assert-CapacityPath (Join-Path $root 'install.lock') $root
$lease=[IO.File]::Open($installLock,'OpenOrCreate','ReadWrite','None')
try {
$publishedHash=if(Test-Path -LiteralPath $statusCommand){Get-ObserverHash $statusCommand}
if($publishedHash -and $publishedHash -ine $hashes[$gateway]){
    $priorPointer=Get-Content -LiteralPath (Join-Path $root 'current.json') -Raw|ConvertFrom-Json
    $priorPath=Assert-CapacityPath ([string]$priorPointer.manifest) $root
    if(-not $priorPath.StartsWith($root+'\',[StringComparison]::OrdinalIgnoreCase) -or
       (Get-ObserverHash $priorPath) -ine $priorPointer.manifest_sha256){throw 'Cannot verify prior status command owner'}
    $prior=Get-Content -LiteralPath $priorPath -Raw|ConvertFrom-Json
    $priorField=$prior.files.PSObject.Properties[$gateway]
    if($null -eq $priorField){$priorField=$prior.files.PSObject.Properties['ops\windows\reboot\Get-WdCapacityStatus.ps1']}
    if($null -eq $priorField -or $publishedHash -ine $priorField.Value){throw 'Existing status command differs; preserve it'}
}
$manifestPath = Join-Path $release 'manifest.json'
[void](Assert-CapacityPath $manifestPath $release)
$manifestJson = $manifest | ConvertTo-Json -Depth 8
if (Test-Path -LiteralPath $release) {
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf) -or
        (Get-Content -LiteralPath $manifestPath -Raw).Trim() -cne $manifestJson.Trim()) {
        throw 'Existing observer release differs or is incomplete; refusing overwrite'
    }
    foreach ($file in $files) {
        if ((Get-ObserverHash (Assert-CapacityPath (Join-Path $release $file) $release)) -cne $hashes[$file]) { throw 'Existing observer release changed' }
    }
    Assert-WdCapacityPythonRuntime -Release $release -Files $runtimePlan.Files -ObserverFiles $hashes
    foreach($kind in $manifest.provider_fallbacks.Keys){
        $copy=Assert-CapacityPath (Join-Path $release $manifest.provider_fallbacks[$kind]) $release
        if((Get-ObserverHash $copy) -ine $manifest[$kind+'_sha256']){throw 'Staged provider executable changed'}
    }
} else {
    $staging=Assert-CapacityPath (Join-Path $root ('.release-'+[guid]::NewGuid().ToString('N'))) $root
    [void](New-Item -ItemType Directory -Path $staging)
    foreach ($file in $files) {
        $target = Assert-CapacityPath (Join-Path $staging $file) $staging
        [void](New-Item -ItemType Directory -Path (Split-Path $target -Parent) -Force)
        Copy-Item -LiteralPath (Join-Path $repo $file) -Destination $target
        if((Get-ObserverHash $target) -ine $hashes[$file]){throw 'Staged observer source changed'}
    }
    Install-WdCapacityPythonRuntime -Plan $runtimePlan -Release $staging -PublishedRelease $release
    Assert-WdCapacityPythonRuntime -Release $staging -Files $runtimePlan.Files -ObserverFiles $hashes
    [void][IO.Directory]::CreateDirectory((Join-Path $staging 'provider-tools'))
    foreach($kind in $manifest.provider_fallbacks.Keys){
        $copy=Assert-CapacityPath (Join-Path $staging $manifest.provider_fallbacks[$kind]) $staging
        [IO.File]::Copy($manifest[$kind],$copy)
        if((Get-ObserverHash $copy) -ine $manifest[$kind+'_sha256']){throw 'Provider executable changed during staging'}
    }
    $manifestJson | Set-Content -LiteralPath (Join-Path $staging 'manifest.json') -Encoding UTF8
    [IO.Directory]::Move($staging,$release)
}
$anchor = (Get-ObserverHash $manifestPath)
$runner = Join-Path $release 'ops\windows\reboot\Invoke-WdCapacityObserver.ps1'
$hostPath = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
$arguments = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' +
    $runner + '" -ManifestPath "' + $manifestPath + '" -ManifestSha256 ' + $anchor
# The launcher waits for the host and returns its exit code (measured), so
# IgnoreNew still prevents overlapping runs. The task's two-minute limit does
# NOT bound the observer through the launcher: on expiry Task Scheduler ends
# the launcher and the host keeps running (measured 2026-09-26). The real
# bound is the collector's own 45-second whole-call timeout. The launcher's
# hash is verified here at install time only, like the runner. A present
# launcher with the wrong hash is refused; an absent one keeps the direct host
# for a new or direct task and refuses to downgrade a silent one.
$silentPrefix = '"' + $hostPath + '" '
$taskExecute = $hostPath
$taskArguments = $arguments
if (Test-Path -LiteralPath $SilentLauncher -PathType Leaf) {
    if ((Get-ObserverHash $SilentLauncher) -ine $SilentLauncherSha256) {
        throw 'Silent task launcher integrity mismatch; refusing registration'
    }
    $taskExecute = $SilentLauncher
    $taskArguments = $silentPrefix + $arguments
} else {
    Write-Warning 'wd_silent_launch.exe is absent; the observer task will flash a console window each minute'
}
# Both registered shapes wrap the same observer invocation. Return that inner
# invocation, or $null for any action this installer did not register.
function Get-ObserverInvocation($TaskAction) {
    if ($TaskAction.Execute -ieq $hostPath) { return [string]$TaskAction.Arguments }
    if ($TaskAction.Execute -ieq $SilentLauncher -and
        ([string]$TaskAction.Arguments).StartsWith($silentPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        return ([string]$TaskAction.Arguments).Substring($silentPrefix.Length)
    }
    return $null
}
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $taskExecute -Argument $taskArguments -WorkingDirectory $release
$triggers = @(
    (New-ScheduledTaskTrigger -AtLogOn -User $identity),
    (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1))
)
# Task Scheduler defaults Priority to 7 (BelowNormal), which can delay
# pre-admission hashing under host load. Use Normal priority (4) while
# keeping the Limited principal, idle/power defaults, and 2-minute bound.
$taskPriority = 4
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable -Priority $taskPriority
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$currentUserSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Get-ObserverTaskOwnerSid($Task) {
    if ($null -eq $Task -or $null -eq $Task.PSObject.Properties['Principal'] -or $null -eq $Task.Principal) { return $null }
    try {
        $owner = [string]$Task.Principal.UserId
        if ($owner -match '^S-\d-') {
            return ([Security.Principal.SecurityIdentifier]::new($owner)).Value
        }
        return ([Security.Principal.NTAccount]::new($owner)).Translate(
            [Security.Principal.SecurityIdentifier]).Value
    } catch { return $null }
}
function Get-ObserverTaskPriority($Task) {
    if ($null -eq $Task -or $null -eq $Task.PSObject.Properties['Settings'] -or $null -eq $Task.Settings) {
        return [pscustomobject]@{Known=$false; Value=$null}
    }
    $prop = $Task.Settings.PSObject.Properties['Priority']
    if ($null -eq $prop -or $null -eq $prop.Value -or $prop.Value -is [bool]) {
        return [pscustomobject]@{Known=$false; Value=$null}
    }
    $parsed = 0
    if ([int]::TryParse([string]$prop.Value, [Globalization.NumberStyles]::Integer, [Globalization.CultureInfo]::InvariantCulture, [ref]$parsed)) {
        return [pscustomobject]@{Known=$true; Value=$parsed}
    }
    return [pscustomobject]@{Known=$false; Value=$null}
}
$old = Get-ScheduledTask -TaskName 'WD-CapacityObserver' -ErrorAction SilentlyContinue
$register=$false
$oldInvocation=$null
if ($old) {
    # Task Scheduler can return DOMAIN\user, user, or a SID for the same owner.
    # Resolve the actual security identity; never authorize by a display name.
    $ownerSid = Get-ObserverTaskOwnerSid $old
    $oldInvocation = if (@($old.Actions).Count -eq 1) { Get-ObserverInvocation $old.Actions[0] } else { $null }
    if ($null -eq $oldInvocation -or
        $ownerSid -cne $currentUserSid -or
        [string]$old.Principal.RunLevel -cne 'Limited') {
        throw 'Existing task is not this exact Limited observer; refusing replacement'
    }
    if ($old.Actions[0].Execute -ieq $SilentLauncher -and $taskExecute -ieq $hostPath) {
        # Match Set-WdTaskConsoleContainment.ps1: a missing launcher must not
        # quietly turn a silent task back into a once-a-minute console flash.
        throw 'Silent task launcher is missing; refusing to downgrade the observer task'
    }
    $oldPriorityInfo = Get-ObserverTaskPriority $old
    $launchShapeDiffers = ($old.Actions[0].Execute -ine $taskExecute)
    $priorityDiffers = ($oldPriorityInfo.Known -and $oldPriorityInfo.Value -ne $taskPriority)
    if ($oldInvocation -ceq $arguments -and $old.Actions[0].WorkingDirectory -ieq $release -and
        ($launchShapeDiffers -or $priorityDiffers)) {
        # Same release, only the launch shape or task priority differs: no code
        # changes, so this needs no -Update, but keep the prior registration as a backup.
        if ([string]$old.State -ceq 'Running') { throw 'Existing observer is still running; retry after its bounded invocation ends' }
        $backupPrefix = if ($launchShapeDiffers) { 'task-before-launch-shape-' } else { 'task-before-priority-' }
        $backup = Join-Path $root ($backupPrefix + [datetime]::UtcNow.ToString('yyyyMMddTHHmmssfffffffZ') + '.xml')
        Export-ScheduledTask -TaskName 'WD-CapacityObserver' | Set-Content -LiteralPath $backup -Encoding UTF8
        $register=$true
    } elseif ($oldInvocation -ceq $arguments -and $old.Actions[0].WorkingDirectory -ieq $release -and -not $oldPriorityInfo.Known) {
        Write-Warning 'Existing observer task priority could not be read; priority was not verified.'
    } elseif ($oldInvocation -cne $arguments -or $old.Actions[0].WorkingDirectory -ine $release) {
        if (-not $Update) { throw 'A verified observer update requires -Apply -Update' }
        $current = Get-Content -LiteralPath (Join-Path $root 'current.json') -Raw | ConvertFrom-Json
        $priorManifest = Assert-CapacityPath ([string]$current.manifest) $root
        if (-not $priorManifest.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase) -or
            (Get-ObserverHash $priorManifest) -cne $current.manifest_sha256) {
            throw 'Previous observer manifest is not verified inside this install root'
        }
        $priorRelease = Split-Path $priorManifest -Parent
        $priorRunner = Join-Path $priorRelease 'ops\windows\reboot\Invoke-WdCapacityObserver.ps1'
        $priorArguments = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' +
            $priorRunner + '" -ManifestPath "' + $priorManifest + '" -ManifestSha256 ' + $current.manifest_sha256
        if ($oldInvocation -cne $priorArguments -or $old.Actions[0].WorkingDirectory -ine $priorRelease -or
            [string]$old.State -ceq 'Running') { throw 'Existing observer differs or is still running; retry after its bounded invocation ends' }
        $backup = Join-Path $root ('task-before-update-' + [datetime]::UtcNow.ToString('yyyyMMddTHHmmssfffffffZ') + '.xml')
        Export-ScheduledTask -TaskName 'WD-CapacityObserver' | Set-Content -LiteralPath $backup -Encoding UTF8
        $register=$true
    }
} else {
    $register=$true
}
# The gateway can serve both legacy and new manifests. Before and after a failed
# registration it still opens the old pointer. A retry recognizes an already
# registered candidate; neither the old release nor a running task is removed.
if($publishedHash -ine $hashes[$gateway]){
    $gatewayPath=Assert-CapacityPath (Join-Path $release $gateway) $release
    $gatewayBytes=[IO.File]::ReadAllBytes($gatewayPath)
    $digest=[Security.Cryptography.SHA256]::Create()
    try { $gatewayHash=[BitConverter]::ToString($digest.ComputeHash($gatewayBytes)).Replace('-','') } finally { $digest.Dispose() }
    if($gatewayHash -ine $hashes[$gateway]){throw 'Published gateway source changed'}
    Publish-ObserverBytes $statusCommand $gatewayBytes
}
if($register){
    if($old){
        # Narrow the race window before replacement: recheck identity, action, and
        # state immediately prior to Register-ScheduledTask (not atomic in Task Scheduler).
        $recheck = Get-ScheduledTask -TaskName 'WD-CapacityObserver' -ErrorAction SilentlyContinue
        $recheckSid = Get-ObserverTaskOwnerSid $recheck
        $recheckAction = if ($null -ne $recheck -and @($recheck.Actions).Count -eq 1) { $recheck.Actions[0] } else { $null }
        $recheckInvocation = if ($null -ne $recheckAction) { Get-ObserverInvocation $recheckAction } else { $null }
        if ($null -eq $recheck -or
            $null -eq $recheckAction -or
            $recheckSid -cne $currentUserSid -or
            [string]$recheck.Principal.RunLevel -cne 'Limited' -or
            $recheckAction.Execute -ine $old.Actions[0].Execute -or
            $recheckInvocation -cne $oldInvocation -or
            $recheckAction.WorkingDirectory -ine $old.Actions[0].WorkingDirectory -or
            [string]$recheck.State -ceq 'Running') {
            throw 'Existing observer changed or started running before replacement; retry after its bounded invocation ends'
        }
    }
    Register-ScheduledTask -TaskName 'WD-CapacityObserver' -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Force:([bool]$old) | Out-Null
}
$pointerPath=Join-Path $root 'current.json'
$pointerJson=[pscustomobject]@{source_commit=$head;release_id=$releaseId;manifest=$manifestPath;manifest_sha256=$anchor;task='WD-CapacityObserver';mode='metadata_only'} | ConvertTo-Json
if(-not [IO.File]::Exists($pointerPath) -or [IO.File]::ReadAllText($pointerPath).Trim() -cne $pointerJson.Trim()){
    Publish-ObserverBytes $pointerPath ([Text.Encoding]::UTF8.GetBytes($pointerJson)) -KeepPriorPointer
}
if(-not $old -or [string]$old.State -ne 'Running'){Start-ScheduledTask -TaskName 'WD-CapacityObserver'}
Get-Content -LiteralPath $pointerPath -Raw
} finally { $lease.Dispose() }

