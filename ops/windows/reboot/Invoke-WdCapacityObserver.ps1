#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ManifestPath,
    [Parameter(Mandatory)][ValidatePattern('^[A-Fa-f0-9]{64}$')][string]$ManifestSha256,
    [ValidateSet('Scheduled','ClaudeHook','ClaudeHookAlert','ClaudeStatusline')][string]$Mode='Scheduled',
    [switch]$PauseNativeCronOnLimit,
    [string]$GuardWorktree='',
    [ValidateSet('','claude-rco-1','claude-rco-2','claude-rco-3','fable-5')][string]$GuardAgent='',
    # Scheduled mode only. Install-WdCapacityObserver.ps1 registers a two-minute
    # ExecutionTimeLimit; a smaller value can only make stage admission stricter.
    [ValidateRange(1,120)][int]$CycleLimitSeconds=120
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
# Monotonic: wall-clock changes cannot stretch or shrink the cycle budget.
$script:cycleClock = [Diagnostics.Stopwatch]::StartNew()
$script:preScriptSampleSeconds = try {
    $started = [Diagnostics.Process]::GetCurrentProcess().StartTime.ToUniversalTime()
    $seconds = ([DateTime]::UtcNow - $started).TotalSeconds - $script:cycleClock.Elapsed.TotalSeconds
    $seconds
} catch { 5.0 }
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
    $stream = [IO.FileStream]::new($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read, 1048576, [IO.FileOptions]::SequentialScan)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
    finally { $sha.Dispose(); $stream.Dispose() }
}
function Get-WdCapacityHookIdentity {
    param($Observation)
    if($Observation.native_thread_id -cnotmatch '^[a-fA-F0-9-]{36}$'){throw 'Invalid native capacity identity'}
    $bin=[IO.Path]::GetFullPath([string]$env:WD_BRIDGE_BIN)
    $bundle=[IO.Path]::GetFullPath((Join-Path $bin '..\..\..'))
    $bridgeManifest=Assert-CapacityPath (Join-Path $bundle 'deployment-manifest.json') $bundle
    if(-not $env:WD_REBOOT_EXPECTED_MANIFEST_HASH -or
       (Get-ObserverHash $bridgeManifest) -ine $env:WD_REBOOT_EXPECTED_MANIFEST_HASH){throw 'Capacity alert has no inherited bridge anchor'}
    $bridge=Get-Content -LiteralPath $bridgeManifest -Raw|ConvertFrom-Json
    foreach($entry in $bridge.files.PSObject.Properties){
        if($entry.Name -notlike 'tools-bootstrap/*'){continue}
        $path=Assert-CapacityPath (Join-Path $bundle $entry.Name) $bundle
        if((Get-ObserverHash $path) -ine $entry.Value){throw 'Capacity alert bridge helper pin changed'}
    }
    if($bin -ine (Join-Path $bundle 'tools-bootstrap\.agent-bridge\bin')){throw 'Invalid bridge helper directory'}
    $evidence=& (Join-Path $bin 'Get-BridgeExecutionEvidence.ps1')|ConvertFrom-Json
    if($evidence.pin_status -cne 'manifest_and_launcher_verified' -or
       $evidence.native_conversation_id -cne $Observation.native_thread_id -or
       $evidence.observed_agent -cnotin @('claude-rco-1','claude-rco-2','claude-rco-3','fable-5')){throw 'Capacity alert native identity is not verified'}
    [pscustomobject]@{agent=[string]$evidence.observed_agent;bin=$bin}
}
function Update-WdNativeCronGuard {
    param($Observation,[string]$Worktree,[string]$Agent)
    if($null -eq $Observation -or $Observation.hook_event_name -cnotin @('Stop','StopFailure')){return}
    $pause=($Observation.hook_event_name -ceq 'StopFailure' -and $Observation.availability_state -ceq 'rate_limited')
    if(-not $pause -and $Observation.hook_event_name -cne 'Stop'){return}
    $identity=Get-WdCapacityHookIdentity $Observation
    if(-not $Agent -or $identity.agent -cne $Agent){throw 'Cron guard agent mismatch'}
    $root=Assert-CapacityPath $Worktree ([IO.Path]::GetPathRoot($Worktree))
    $path=Assert-CapacityPath (Join-Path $root '.claude\settings.local.json') $root
    $statePath=Assert-CapacityPath (Join-Path $root '.claude\wd-capacity-cron-guard.json') $root
    $mutex=[Threading.Mutex]::new($false,('Local\WD-CapacityCron-'+$Agent))
    $held=$false
    try{
        try{$held=$mutex.WaitOne(0)}catch [Threading.AbandonedMutexException]{$held=$true}
        if(-not $held){throw 'Cron guard update already running'}
        $before=Get-ObserverHash $path
        $settings=Get-Content -LiteralPath $path -Raw|ConvertFrom-Json
        $state=if(Test-Path -LiteralPath $statePath){Get-Content -LiteralPath $statePath -Raw|ConvertFrom-Json}else{$null}
        if($state -and ($state.agent -cne $Agent -or $state.native_thread_id -cne $Observation.native_thread_id)){throw 'Cron pause belongs to another native session; reconcile explicitly'}
        $envField=$settings.PSObject.Properties['env']
        $setting=if($envField){$settings.env.PSObject.Properties['CLAUDE_CODE_DISABLE_CRON']}else{$null}
        function Save-CronGuardState($Value) {
            $temporary=$statePath+'.'+[guid]::NewGuid().ToString('N')+'.tmp'
            try{
                $bytes=[Text.Encoding]::UTF8.GetBytes(($Value|ConvertTo-Json -Depth 16))
                $stream=[IO.File]::Open($temporary,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
                try{$stream.Write($bytes,0,$bytes.Length);$stream.Flush($true)}finally{$stream.Dispose()}
                if(Test-Path -LiteralPath $statePath){[IO.File]::Replace($temporary,$statePath,[NullString]::Value)}
                else{[IO.File]::Move($temporary,$statePath)}
            }finally{if(Test-Path -LiteralPath $temporary){Remove-Item -LiteralPath $temporary}}
        }
        # Claude hot-reloads explicit values into its process environment, but
        # deleting a settings key does not clear an already imported value.
        # Retain our explicit false value with exact ownership for later cycles.
        $ownedResume=($state -and $state.state -cin @('resumed','resume_intent') -and
            $setting -and $setting.Value -ceq '0' -and $before -ceq $state.resumed_settings_sha256)
        if($pause){
            if($state){
                if($state.state -cin @('pause_intent','paused') -and $setting -and $setting.Value -ceq '1' -and
                   ($state.state -ceq 'paused' -or $before -ceq $state.paused_settings_sha256)){return}
                if(-not $ownedResume){throw 'Interrupted or changed cron state needs reconciliation; no automatic overwrite'}
            }
            # Never take ownership of an existing user setting, even "0".
            if($setting -and -not $ownedResume){throw 'Existing cron override preserved; pause ownership unavailable'}
            if(-not $envField){$settings|Add-Member NoteProperty env ([pscustomobject]@{})}
            $settings.env|Add-Member NoteProperty CLAUDE_CODE_DISABLE_CRON '1' -Force
            $afterBytes=[Text.Encoding]::UTF8.GetBytes(($settings|ConvertTo-Json -Depth 64))
            $sha=[Security.Cryptography.SHA256]::Create()
            try{$afterHash=[BitConverter]::ToString($sha.ComputeHash($afterBytes)).Replace('-','')}finally{$sha.Dispose()}
            $state=[ordered]@{schema='wd.native-cron-guard.v1';agent=$Agent;native_thread_id=$Observation.native_thread_id;
                alert_id=$Observation.alert_id;paused_at=$Observation.observed_at;state='pause_intent';settings_sha256=$before;paused_settings_sha256=$afterHash}
            Save-CronGuardState $state
        }else{
            if(-not $state){return}
            if($ownedResume){
                if($state.state -cne 'resumed'){$state.state='resumed';Save-CronGuardState $state}
                return
            }
            if($state.state -cnotin @('paused','pause_intent','resume_intent')){throw 'Resumed cron setting changed; preserve operator override'}
            if($state.state -cne 'paused' -and $before -cne $state.paused_settings_sha256){throw 'Unconfirmed cron ownership; reconcile explicitly'}
            if(-not $setting -or $setting.Value -cne '1'){throw 'Owned cron override changed; preserve settings and reconcile'}
            $settings.env.CLAUDE_CODE_DISABLE_CRON='0'
            $resumeBytes=[Text.Encoding]::UTF8.GetBytes(($settings|ConvertTo-Json -Depth 64))
            $sha=[Security.Cryptography.SHA256]::Create()
            try{$resumeHash=[BitConverter]::ToString($sha.ComputeHash($resumeBytes)).Replace('-','')}finally{$sha.Dispose()}
            $state.state='resume_intent'
            $state|Add-Member NoteProperty resumed_settings_sha256 $resumeHash -Force
            Save-CronGuardState $state
        }
        $temp=$path+'.'+[guid]::NewGuid().ToString('N')+'.tmp'
        try{
            [IO.File]::WriteAllText($temp,($settings|ConvertTo-Json -Depth 64),(New-Object Text.UTF8Encoding($false)))
            if((Get-ObserverHash $path) -cne $before){throw 'Cron settings changed concurrently'}
            [IO.File]::Replace($temp,$path,[NullString]::Value)
        }finally{if(Test-Path -LiteralPath $temp){Remove-Item -LiteralPath $temp}}
        $state.state=if($pause){'paused'}else{'resumed'}
        Save-CronGuardState $state
    }finally{if($held){$mutex.ReleaseMutex()};$mutex.Dispose()}
}
function Publish-WdCapacityAlert {
    param($Observation,[string]$Store)
    if($null -eq $Observation){return}
    if($Observation.hook_event_name -cne 'StopFailure' -or $Observation.alert_id -cnotmatch '^[a-f0-9]{32}$'){throw 'Invalid native capacity alert'}
    $identity=Get-WdCapacityHookIdentity $Observation
    $agent=$identity.agent;$bin=$identity.bin
    $stateRoot=Assert-CapacityPath (Join-Path (Split-Path $Store -Parent) 'bridge-alerts') (Split-Path $Store -Parent)
    [void][IO.Directory]::CreateDirectory($stateRoot)
    $path=Assert-CapacityPath (Join-Path $stateRoot ($Observation.alert_id+'.json')) $stateRoot
    $mutex=[Threading.Mutex]::new($false,('Local\WD-CapacityAlert-'+$Observation.alert_id))
    $held=$false
    try {
        try{$held=$mutex.WaitOne(0)}catch [Threading.AbandonedMutexException]{$held=$true}
        if(-not $held){return}
        $requestId='capacity-'+$Observation.alert_id
        if(Test-Path -LiteralPath $path){
            $prior=Get-Content -LiteralPath $path -Raw|ConvertFrom-Json
            if($prior.request_id -cne $requestId -or $prior.agent -cne $agent -or $prior.native_thread_id -cne $Observation.native_thread_id){throw 'Capacity alert intent identity changed'}
            if($prior.state -ceq 'canonical'){return}
            # A previous send may have appended before its receipt was persisted.
            # Reconcile exact identity; never blindly replay an uncertain send.
            $raw=& (Join-Path $bin 'Read-AgentBridge.ps1') -Raw -NoAckReceived -NoContinuity -Tail 1200 6>$null
            $rows=$raw|ConvertFrom-Json
            $found=@($rows|Where-Object {
                $null -ne $_.PSObject.Properties['request_id'] -and $_.request_id -ceq $requestId -and
                $_.agent -ceq $agent -and $null -ne $_.payload -and
                $null -ne $_.payload.PSObject.Properties['alert_id'] -and $_.payload.alert_id -ceq $Observation.alert_id
            })
            if($found.Count -eq 1){$prior.state='canonical';$prior|ConvertTo-Json -Depth 8|Set-Content -LiteralPath $path -Encoding UTF8}
            else{[Console]::Error.WriteLine('WD capacity alert requires reconciliation: '+$requestId)}
            return
        }
        $record=[ordered]@{schema='wd.capacity-alert-delivery.v1';request_id=$requestId;agent=$agent;
            native_thread_id=$Observation.native_thread_id;state='send_pending';observed_at=$Observation.observed_at}
        $bytes=[Text.Encoding]::UTF8.GetBytes(($record|ConvertTo-Json -Compress))
        $stream=[IO.File]::Open($path,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
        try{$stream.Write($bytes,0,$bytes.Length);$stream.Flush($true)}finally{$stream.Dispose()}
        $payload=[ordered]@{schema='wd.capacity-blocked-notice.v1';alert_id=$Observation.alert_id;
            affected_agent=$agent;native_thread_id=$Observation.native_thread_id;observation=$Observation;
            origin='automatic_native_hook';model_authored=$false;authority_effect='none';requires_reply=$true;
            result_contract=@{schema='wd.task-result-contract.v1';required=@('disposition','next_action');
                types=@{disposition='string';next_action='string'};additional_properties=$false}}
        $message='Automatic native capacity failure observation, not a model-authored task reply. Inspect the exact request and shared capacity status. Preserve pending work; do not treat this as completion or as a failure bound to a particular task. Avoid assigning more work to the blocked lane. Coordinate a suitable existing worker under current operator authority, or report the blocker. No account change, paid credits, model switch, claim release, blind retry or reviewer-authority transfer is authorized by this notice.'
        $receipt=& (Join-Path $bin 'Write-AgentEvent.ps1') -Agent $agent -Type blocked -Status blocked -To codex-lead-1 -TaskId ('capacity/native/'+$Observation.alert_id) -RequestId $requestId -Message $message -PayloadJson ($payload|ConvertTo-Json -Depth 16 -Compress) -ReceiptJson
        $event=$receipt|ConvertFrom-Json
        if($event.request_id -cne $requestId -or $event._bridge_delivery.canonical_durable -ne $true){throw 'Capacity notice canonical receipt unavailable; reconcile intent'}
        $record.state='canonical'
        $record|ConvertTo-Json -Depth 8|Set-Content -LiteralPath $path -Encoding UTF8
    }finally{if($held){$mutex.ReleaseMutex()};$mutex.Dispose()}
}
# Scheduled cycle admission. On expiry of the task limit Task Scheduler ends only
# the launcher, and a host that keeps running loses the IgnoreNew guarantee that
# no second host starts. A stage, the first one included, starts only while its
# worst case still fits; otherwise it waits for a later cycle.
$script:WdCycleStages = @('gemini','grok','codex')
$script:WdCycleExitMarginSeconds = 3.0
$script:WdCycleCadenceSeconds = 60.0
function Get-WdCycleStageCost {
    param([Parameter(Mandatory)][string]$Provider,[switch]$PinUnavailable)
    # Seconds one admitted collector run may take, for the collector at this release.
    # Cold start 5 (measured 2.6-3.8 below normal priority on a busy host).
    # SQLite: the 5 s busy timeout applies to each lock a write takes in turn, shared
    # (schema and reads), reserved (write) and exclusive (commit), so each store
    # connection may wait 3 x 5. A worker stage opens 2 (reservation, result), Codex 2
    # (poll reservation, observation), a stage without a verified executable 1 (the
    # collector only records the failed pin).
    # Provider read with teardown:
    #   gemini: 45 read + 2 kill wait + 2 reap wait + 5 job drain + 4 x 0.05 reader joins = 54.2
    #   grok:   20 read + 2 kill wait + 2 reap wait + 2 x 0.05 reader joins = 24.1
    #   codex:  45 whole call + 2 exit wait after closing stdin + 2 reap wait after the kill = 49
    #           (the collector's reap fix bounds that last wait; before it, it has no bound)
    $coldStart = 5.0
    $connection = 3 * 5.0
    if($PinUnavailable){return $coldStart + 1 * $connection}
    switch -CaseSensitive ($Provider) {
        'gemini' { return $coldStart + 2 * $connection + 54.2 }
        'grok' { return $coldStart + 2 * $connection + 24.1 }
        'codex' { return $coldStart + 2 * $connection + 49.0 }
    }
    throw 'Unknown capacity cycle stage'
}
function Get-WdCycleOrder {
    param([string[]]$Deferred,[Parameter(Mandatory)][string[]]$Configured)
    # Deferred stages first, oldest deferral first, then the usual order.
    $order = New-Object Collections.Generic.List[string]
    foreach($stage in @($Deferred)){
        if($Configured -ccontains $stage -and -not $order.Contains($stage)){$order.Add($stage)}
    }
    foreach($stage in $Configured){if(-not $order.Contains($stage)){$order.Add($stage)}}
    return ,$order.ToArray()
}
function Get-WdCyclePreScriptSeconds {
    param([Parameter(Mandatory)][double]$LimitSeconds)
    # Host start before this script's first line (sampled once at entry, clamped).
    $seconds = [double]$script:preScriptSampleSeconds
    if($seconds -lt 0){return 0.0}
    if($seconds -gt $LimitSeconds){return $LimitSeconds}
    return $seconds
}
function Read-WdCycleDeferrals {
    param([Parameter(Mandatory)][string]$Path)
    if(-not [IO.File]::Exists($Path)){return ,@()}
    try{
        $record = [IO.File]::ReadAllText($Path) | ConvertFrom-Json
        if($null -eq $record -or $null -eq $record.PSObject.Properties['schema'] -or
           $record.schema -cne 'wd.capacity-cycle-deferrals.v1' -or
           $null -eq $record.PSObject.Properties['deferred']){throw 'unsupported record'}
        $list = New-Object Collections.Generic.List[string]
        foreach($stage in @($record.deferred)){
            if($stage -is [string] -and $script:WdCycleStages -ccontains $stage -and -not $list.Contains($stage)){$list.Add($stage)}
        }
        return ,$list.ToArray()
    }catch{
        [Console]::Error.WriteLine('WD capacity cycle deferral record unreadable; usual stage order used.')
        return ,@()
    }
}
function Save-WdCycleDeferrals {
    param([Parameter(Mandatory)][string]$Path,[string[]]$Deferred)
    $record = [ordered]@{schema='wd.capacity-cycle-deferrals.v1';deferred=@($Deferred);
        updated_at_utc=[DateTime]::UtcNow.ToString('o')}
    $temporary = $Path + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try{
        [IO.File]::WriteAllText($temporary,($record | ConvertTo-Json -Compress),(New-Object Text.UTF8Encoding($false)))
        if([IO.File]::Exists($Path)){[IO.File]::Replace($temporary,$Path,[NullString]::Value)}
        else{[IO.File]::Move($temporary,$Path)}
    }catch{
        # Losing the record only loses priority; the collector still finds the stage due.
        [Console]::Error.WriteLine('WD capacity cycle deferral record not saved: ' + $_.Exception.Message)
    }finally{if([IO.File]::Exists($temporary)){[IO.File]::Delete($temporary)}}
}
function Write-WdCycleDecision {
    param([string]$Decision,[string]$Provider,[double]$Elapsed,[double]$Cost,[double]$Deadline)
    $line = [ordered]@{cycle_admission=$Decision;provider=$Provider;elapsed_s=[Math]::Round($Elapsed,1);
        cost_s=[Math]::Round($Cost,1);deadline_s=[Math]::Round($Deadline,1)}
    [Console]::Out.WriteLine(($line | ConvertTo-Json -Compress))
}
try {
if($PauseNativeCronOnLimit -and ($Mode -cne 'ClaudeHookAlert' -or -not $GuardWorktree -or -not $GuardAgent)){throw 'Explicit native hook guard configuration required'}
$ManifestPath=Assert-CapacityPath $ManifestPath ([IO.Path]::GetPathRoot($ManifestPath))
if ((Get-ObserverHash $ManifestPath) -ine $ManifestSha256) { throw 'Observer manifest changed' }
$manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
if ($manifest.schema -cne 'wd.capacity-observer-install.v1' -or $manifest.execution_mode -cne 'metadata_only') {
    throw 'Unsupported observer configuration'
}
$root = Split-Path ([IO.Path]::GetFullPath($ManifestPath)) -Parent
foreach ($property in $manifest.files.PSObject.Properties) {
    $path = Assert-CapacityPath (Join-Path $root $property.Name) $root
    if (-not $path.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase) -or
        (Get-ObserverHash $path) -ine $property.Value) { throw 'Observer code changed or escaped release' }
}
function Assert-ObserverExecutable([string]$Kind) {
    $path = [string]$manifest.$Kind
    if(-not [IO.Path]::IsPathRooted($path) -or [IO.Path]::GetExtension($path) -ine '.exe'){
        throw 'Observer needs an absolute native executable'
    }
    [void](Assert-CapacityPath $path ([IO.Path]::GetPathRoot($path)))
    if ((Get-ObserverHash $path) -ine $manifest.($Kind + '_sha256')) {
        throw 'Observer executable changed; reinstall after verified CLI update'
    }
}
if($manifest.PSObject.Properties['python_runtime_files']){
    $runtimeHelper='ops\windows\reboot\WdCapacityPythonRuntime.ps1'
    if(-not $manifest.files.PSObject.Properties[$runtimeHelper] -or
       $manifest.python -ine (Join-Path $root 'python\python.exe')){throw 'Private runtime is not pinned'}
    . (Join-Path $root $runtimeHelper)
    Assert-WdCapacityPythonRuntime -Release $root -Files $manifest.python_runtime_files -ObserverFiles $manifest.files
    $pythonPath = [string]$manifest.python
    if(-not [IO.Path]::IsPathRooted($pythonPath) -or [IO.Path]::GetExtension($pythonPath) -ine '.exe'){
        throw 'Observer needs an absolute native executable'
    }
    [void](Assert-CapacityPath $pythonPath ([IO.Path]::GetPathRoot($pythonPath)))
    $runtimePins = Get-WdPythonPinMap $manifest.python_runtime_files
    if(-not $runtimePins.Contains('python.exe') -or [string]$manifest.python_sha256 -ine [string]$runtimePins['python.exe']){
        throw 'Observer executable changed; reinstall after verified CLI update'
    }
}else{
    Assert-ObserverExecutable 'python'
}
function Get-ObserverProviderExecutable([string]$Kind) {
    $paths=@()
    $copies=$manifest.PSObject.Properties['provider_fallbacks']
    if($copies){
        $field=$copies.Value.PSObject.Properties[$Kind]
        if(-not $field -or $field.Value -cne ('provider-tools\'+$Kind+'.exe')){throw 'Invalid private provider path'}
        $paths+=Assert-CapacityPath (Join-Path $root $field.Value) $root
    }
    $paths+=[string]$manifest.$Kind
    foreach($path in $paths){
        if(-not [IO.Path]::IsPathRooted($path) -or [IO.Path]::GetExtension($path) -ine '.exe'){continue}
        $stream=$null
        try{
            [void](Assert-CapacityPath $path ([IO.Path]::GetPathRoot($path)))
            $stream=[IO.FileStream]::new($path,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read,1048576,[IO.FileOptions]::SequentialScan)
            $sha=[Security.Cryptography.SHA256]::Create()
            try{$hash=[BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','')}finally{$sha.Dispose()}
            if($hash -ieq $manifest.($Kind+'_sha256')){
                $script:providerImage=$stream
                $stream=$null
                return $path
            }
        }catch [Management.Automation.PipelineStoppedException]{throw}
        catch [IO.IOException]{continue}
        catch [UnauthorizedAccessException]{continue}
        finally{if($stream){$stream.Dispose()}}
    }
    throw 'Verified provider executable unavailable'
}
$collector = Join-Path $root 'tools\bridge_capacity_collector.py'
[void](Assert-CapacityPath $manifest.store ([IO.Path]::GetPathRoot($manifest.store)))
if($Mode -cne 'Scheduled'){
    $buffer=New-Object char[] (2097152+1)
    $length=[Console]::In.ReadBlock($buffer,0,$buffer.Length)
    if($length -gt 2097152){throw 'Native metadata input exceeds bound'}
    $payload=New-Object string($buffer,0,$length)
    $OutputEncoding=New-Object Text.UTF8Encoding($false)
    $arguments=@('-E','-s','-S','-B',$collector,'--store',[string]$manifest.store)
    if($Mode -cin @('ClaudeHook','ClaudeHookAlert')){$arguments+='--claude-hook'}else{$arguments+=@('--provider','claude','--statusline')}
    if($Mode -ceq 'ClaudeHookAlert'){
        $arguments+=$(if($PauseNativeCronOnLimit){'--emit-lifecycle'}else{'--emit-alert'})
        $nativeOutput=$payload | & $manifest.python @arguments
        if($LASTEXITCODE -ne 0){throw 'Native failure observation failed'}
        if($nativeOutput){
            $observation=$nativeOutput|ConvertFrom-Json
            if($PauseNativeCronOnLimit){
                try{Update-WdNativeCronGuard $observation $GuardWorktree $GuardAgent}
                catch{[Console]::Error.WriteLine('WD native cron guard requires reconciliation: '+$_.Exception.Message)}
            }
            if($observation -and $observation.hook_event_name -ceq 'StopFailure'){Publish-WdCapacityAlert -Observation $observation -Store $manifest.store}
        }
    }else{$payload | & $manifest.python @arguments}
    # Telemetry cannot block a Stop hook or ask the model to continue.
    exit 0
}
$workerFailed=$false
$codexExit=0
$script:providerImage=$null
$configured=@()
foreach($kind in @('agy','grok')){
    if($null -eq $manifest.PSObject.Properties[$kind]){continue}
    foreach($leaf in @('tools\bridge_capacity_collector.py','tools\bridge_capacity_advisor.py',
                       'tools\wd_agy_capacity.py','tools\wd_grok_capacity.py')){
        if($null -eq $manifest.files.PSObject.Properties[$leaf]){throw 'Worker usage adapter is not pinned'}
    }
    $configured+=$(if($kind -ceq 'agy'){'gemini'}else{'grok'})
}
$configured+='codex'
$storeDirectory=Split-Path ([IO.Path]::GetFullPath([string]$manifest.store)) -Parent
$deferralPath=Assert-CapacityPath (Join-Path $storeDirectory 'capacity-cycle-deferrals.json') $storeDirectory
$deferredBefore=Read-WdCycleDeferrals $deferralPath
$order=Get-WdCycleOrder -Deferred $deferredBefore -Configured $configured
# Seconds on the monotonic clock by which every admitted stage must have ended.
$preScriptSeconds=Get-WdCyclePreScriptSeconds $CycleLimitSeconds
$deadline=$CycleLimitSeconds-$preScriptSeconds-$script:WdCycleExitMarginSeconds
# Once an already-deferred stage is deferred again in a cycle that already started
# earlier work, non-deferred stages yield at the 60 s scheduler cadence so an
# overrun past 60 s cannot skip the next IgnoreNew trigger and starve the queue.
$cadenceDeadline=[Math]::Min([double]$CycleLimitSeconds,$script:WdCycleCadenceSeconds)-$preScriptSeconds-$script:WdCycleExitMarginSeconds
$deferred=New-Object Collections.Generic.List[string]
$started=$false
$repeatedDeferral=$false
$firstPostHashStalled=$null
foreach($provider in $order){
    # A stage not started writes no reservation or row: its previous observation
    # stays, the collector still finds it due, and it keeps its place ahead of the
    # usual order next cycle. insufficient_time: no stage of this cycle had started
    # yet (host start, pin checks and hashing left too little). deferred: earlier
    # stages of this cycle used the time.
    $cost=Get-WdCycleStageCost $provider
    $decision=if($started){'deferred'}else{'insufficient_time'}
    $stageDeadline=if($started -and $repeatedDeferral -and ($deferredBefore -cnotcontains $provider)){$cadenceDeadline}else{$deadline}
    if($script:cycleClock.Elapsed.TotalSeconds+$cost -gt $stageDeadline){
        Write-WdCycleDecision $decision $provider $script:cycleClock.Elapsed.TotalSeconds $cost $stageDeadline
        $deferred.Add($provider)
        if($deferredBefore -ccontains $provider){$repeatedDeferral=$true}
        continue
    }
    $kind=if($provider -ceq 'gemini'){'agy'}else{$provider}
    $executable=$null
    try{$executable=Get-ObserverProviderExecutable $kind}catch{
        # Omit the executable so the collector records the failed pin.
        # Its exit code reports whether the observation could be persisted.
        if($provider -ceq 'codex'){[Console]::Error.WriteLine('Codex capacity executable pin unavailable. Verify the CLI before updating the observer.')}
        $cost=Get-WdCycleStageCost $provider -PinUnavailable
    }
    # Hashing a large executable takes real time; decide again before starting.
    if($script:cycleClock.Elapsed.TotalSeconds+$cost -gt $stageDeadline){
        if($script:providerImage){$script:providerImage.Dispose();$script:providerImage=$null}
        Write-WdCycleDecision $decision $provider $script:cycleClock.Elapsed.TotalSeconds $cost $stageDeadline
        $deferred.Add($provider)
        if($deferredBefore -ccontains $provider){$repeatedDeferral=$true}
        if($null -eq $firstPostHashStalled){$firstPostHashStalled=$provider}
        continue
    }
    $started=$true
    if($provider -ceq 'codex'){
        $arguments=@('-E','-s','-S','-B',$collector,'--provider','codex','--store',[string]$manifest.store,'--scheduled')
        if($null -ne $executable){$arguments+=@('--codex-executable',$executable)}
    }else{
        $arguments=@('-E','-s','-S','-B',$collector,'--store',[string]$manifest.store,'--worker-usage',$provider)
        if($null -ne $executable){$arguments+=@('--worker-executable',$executable)}
    }
    try{& $manifest.python @arguments}finally{if($script:providerImage){$script:providerImage.Dispose();$script:providerImage=$null}}
    if($LASTEXITCODE -ne 0){if($provider -ceq 'codex'){$codexExit=$LASTEXITCODE}else{$workerFailed=$true}}
}
if($null -ne $firstPostHashStalled){
    $stalledIndex=$deferred.IndexOf($firstPostHashStalled)
    if($stalledIndex -ge 0 -and $stalledIndex -lt ($deferred.Count - 1)){
        $deferred.RemoveAt($stalledIndex)
        $deferred.Add($firstPostHashStalled)
    }
}
if((@($deferredBefore) -join ',') -cne (@($deferred) -join ',')){Save-WdCycleDeferrals $deferralPath $deferred.ToArray()}
if($codexExit -ne 0){exit $codexExit}
if($workerFailed){exit 2}
exit 0
} catch {
    if($Mode -cne 'Scheduled'){
        [Console]::Error.WriteLine('WD capacity native metadata unavailable: '+$_.Exception.Message)
        if($Mode -ceq 'ClaudeStatusline'){Write-Output 'WD capacity | observation unavailable'}
        exit 0
    }
    throw
}

