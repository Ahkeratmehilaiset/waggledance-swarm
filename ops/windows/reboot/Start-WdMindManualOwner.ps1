#requires -Version 5.1
<#
.SYNOPSIS
    Manual, opt-in owner control for a pinned Mind bundle.
.DESCRIPTION
    Dot-source this file from the candidate bundle in an interactive operator
    PowerShell session. Start-WdMindManualOwner -Enabled returns a retained
    handle; use Get-WdMindManualOwnerStatus and Stop-WdMindManualOwner in the
    same session. Stop closes the control pipe; poll the status until STOPPED
    confirms cooperative cleanup. No process termination is attempted. An
    uncertain owner remains HOLD. Closing the owning PowerShell session is not
    a verified shutdown.
    The bundled candidate CLI obtains the shared OS reservation itself.
    Live packaging and production startup have not been verified.
    History owner (off by default). -EnableHistoryOwner and -OwnerHistorySha256
    are given together or not at all. The digest is the SHA-256 of the bundle
    file wd-mind-owner-history.json, 64 lower-case hex, and must equal that
    file's own manifest pin; the grant must name this bundle's pinned history
    (wd-mind-history-prefix.json) and the operator policy. Only then does the child receive
    WD_MIND_OWNER_HISTORY_SHA256; an inherited value never reaches it. The
    child validates manifest, grant and policy itself. Its one bound line is a
    statement by the child, never readiness and never authentication: read it
    with Get-WdMindManualOwnerHistoryBinding. A missing line means never bound.
.EXAMPLE
    . (Join-Path $BundleRoot 'Start-WdMindManualOwner.ps1')
    $owner = Start-WdMindManualOwner -Enabled -BundleRoot $BundleRoot `
        -ExpectedManifestHash $ManifestSha256 -OperatorPolicyPath $PolicyPath `
        -OperatorPolicySha256 $PolicySha256 -OperatorApprovalReferenceSha256 $ApprovalSha256 `
        -BridgePythonPath $BridgePythonPath -BridgePythonSha256 $BridgePythonSha256
    Get-WdMindManualOwnerStatus -Owner $owner
    Stop-WdMindManualOwner -Owner $owner
    Get-WdMindManualOwnerCloseDiagnostic -Owner $owner
#>
$script:WdMindManualOwnerHelperText = $MyInvocation.MyCommand.ScriptBlock.Ast.Extent.Text

function Read-WdMindManualPinnedBytes {
    param([string] $Path, [string] $Sha256, [int] $MaxBytes)
    if (-not [IO.Path]::IsPathRooted($Path) -or $Sha256 -cnotmatch '\A[0-9a-fA-F]{64}\z') { throw 'mind_manual_pin' }
    $pathFull = [IO.Path]::GetFullPath($Path)
    $current = $pathFull
    while ($current) {
        if (([IO.File]::GetAttributes($current) -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'mind_manual_path' }
        $parent = [IO.Path]::GetDirectoryName($current)
        if (-not $parent -or $parent -ceq $current) { break }
        $current = $parent
    }
    $stream = [IO.File]::Open($pathFull,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
    try {
        if ($stream.Length -lt 1 -or $stream.Length -gt $MaxBytes) { throw 'mind_manual_size' }
        $bytes = New-Object byte[] ([int]$stream.Length)
        $offset = 0
        while ($offset -lt $bytes.Length) {
            $n = $stream.Read($bytes,$offset,$bytes.Length-$offset)
            if ($n -le 0) { throw 'mind_manual_read' }
            $offset += $n
        }
        if ($stream.ReadByte() -ne -1) { throw 'mind_manual_changed' }
    } finally { $stream.Dispose() }
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $actual = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-','').ToLowerInvariant() }
    finally { $sha.Dispose() }
    if ($actual -cne $Sha256.ToLowerInvariant()) { throw 'mind_manual_pin' }
    return ,$bytes
}

function Get-WdMindManualOwnerRecord {
    param([Parameter(Mandatory)] $Owner)
    if ($null -eq $Owner -or $Owner.Token -cnotmatch '\A[0-9a-f]{32}\z' -or
        -not (Test-Path variable:global:WdMindManualOwnerRecords) -or
        -not $global:WdMindManualOwnerRecords.ContainsKey([string]$Owner.Token)) { throw 'mind_manual_owner_refused' }
    return $global:WdMindManualOwnerRecords[[string]$Owner.Token]
}

function Get-WdMindManualOwnerIndexRefresh {
    <# The one index_refresh value this session's status frames may carry:
       OWNER_IDLE when this start handed the child a checked history owner
       grant, NOT_SCHEDULED otherwise. It follows what was requested at start,
       never a line of the child, and it is not readiness or a refresh result. #>
    param([Parameter(Mandatory)] $Record)
    if ($Record.ContainsKey('HistoryOwnerGrant') -and
        [string]$Record.HistoryOwnerGrant -cmatch '\A[0-9a-f]{64}\z') { return 'OWNER_IDLE' }
    return 'NOT_SCHEDULED'
}

function Update-WdMindManualOwner {
    param([Parameter(Mandatory)] $Record)
    try {
        foreach ($which in @('Out','Err')) {
            $task=$Record[($which+'Read')]
            if ($null -eq $task -or -not $task.IsCompleted) { continue }
            $count=$task.GetAwaiter().GetResult()
            if ($count -eq 0) { $Record[($which+'Done')]=$true; $Record[($which+'Read')]=$null; continue }
            if ($which -ceq 'Err') { throw 'mind_manual_stderr' }
            $buffer=$Record.OutBuffer
            for($i=0;$i -lt $count;$i++) {
                if ($buffer[$i] -eq 10) {
                    if ($Record.Line.Length -eq 0 -or $Record.Line.Length -gt 1024) { throw 'mind_manual_status' }
                    $lineBytes=$Record.Line.ToArray()
                    $lineLength=$lineBytes.Length
                    if($lineLength -gt 0 -and $lineBytes[$lineLength-1] -eq 13){$lineLength--}
                    $line=[Text.Encoding]::ASCII.GetString($lineBytes,0,$lineLength)
                    $Record.Line.SetLength(0)
                    $matched=$false
                    if ($Record.ContainsKey('PreAnchorFailed') -and $Record.PreAnchorFailed) { throw 'mind_manual_status' }
                    $preAnchor='{"authority":"none","reason":"IMPORT","schema":"wd.mind-local-owner-preanchor-diagnostic.v1"}'
                    if ($line -ceq $preAnchor -and $Record.ContainsKey('DiagnosticsEnabled') -and $Record.DiagnosticsEnabled -and
                        $Record.ReportedState -ceq '' -and [int]$Record.DiagnosticCount -eq 0) {
                        $Record.PreAnchorFailed=$true
                        $Record.ReportedState='HOLD'
                        $Record.StartDiagnostic=[pscustomobject]@{schema='wd.mind-local-owner-preanchor-diagnostic.v1';
                            reason='IMPORT';authority='none'}
                        $Record.DiagnosticCount=1
                        $matched=$true
                    }
                    foreach($state in @('STARTING','READY','HOLD','STOPPED')) {
                        # Exactly this session's value: any other index_refresh matches
                        # nothing and is refused below, in every state.
                        $expected='{"authority":"none","caller_authentication":"UNKNOWN","index_refresh":"'+
                            (Get-WdMindManualOwnerIndexRefresh $Record)+'",'+
                            '"manifest_sha256":"'+$Record.Manifest+'","schema":"wd.mind-local-owner-status.v1",'+
                            '"source_authentication":"UNKNOWN","state":"'+$state+'"}'
                        if($line -ceq $expected){$Record.ReportedState=$state;$matched=$true;break}
                    }
                    # History owner bound line: only when this start asked for it, only
                    # for this grant and manifest, only while STARTING, and only once.
                    # Any other line of that schema matches nothing and is refused below.
                    if (-not $matched -and $Record.ContainsKey('HistoryOwnerGrant') -and
                        [string]$Record.HistoryOwnerGrant -cmatch '\A[0-9a-f]{64}\z' -and
                        $line -ceq ('{"authority":"none","grant_sha256":"'+[string]$Record.HistoryOwnerGrant+
                            '","manifest_sha256":"'+$Record.Manifest+'","schema":"wd.mind-history-owner-bound.v1"}') -and
                        $Record.ReportedState -ceq 'STARTING' -and -not $Record.Stopping -and
                        $Record.ContainsKey('HistoryOwnerBound') -and -not $Record.HistoryOwnerBound) {
                        $Record.HistoryOwnerBound=$true
                        $matched=$true
                    }
                    # History owner refusal reason: this one exact line, only in a session
                    # that handed over a grant, only after its bound line was accepted, only
                    # while the child reports HOLD, and only once. Any other line of that
                    # schema, and this line anywhere else, matches nothing and is refused below.
                    if (-not $matched -and
                        $line -ceq '{"authority":"none","reason":"OWNER_REBIND_REQUIRED","schema":"wd.mind-history-owner-hold.v1"}' -and
                        (Get-WdMindManualOwnerIndexRefresh $Record) -ceq 'OWNER_IDLE' -and
                        $Record.ContainsKey('HistoryOwnerBound') -and $Record.HistoryOwnerBound -and
                        $Record.ReportedState -ceq 'HOLD' -and
                        $Record.ContainsKey('HistoryOwnerHoldReason') -and $null -eq $Record.HistoryOwnerHoldReason) {
                        $Record.HistoryOwnerHoldReason='OWNER_REBIND_REQUIRED'
                        $matched=$true
                    }
                    $closeDiagnostic='{"authority":"none","reason":"BOUND_EXPIRED_WORKER_UNCONFIRMED","schema":"wd.mind-local-owner-close-diagnostic.v1"}'
                    if (-not $matched -and $line -ceq $closeDiagnostic -and $Record.Stopping -and
                        $Record.ReportedState -cne 'STOPPED' -and $null -eq $Record.CloseDiagnostic) {
                        $Record.CloseDiagnostic=[pscustomobject]@{schema='wd.mind-local-owner-close-diagnostic.v1';
                            reason='BOUND_EXPIRED_WORKER_UNCONFIRMED';authority='none'}
                        $matched=$true
                    }
                    if (-not $matched -and $Record.ContainsKey('DiagnosticsEnabled') -and $Record.DiagnosticsEnabled -and $Record.ReportedState -ceq 'HOLD') {
                        $reasons=@('BINDING_CHECK','CACHE_PREFLIGHT','WORKER_SETUP','HANDLER_BUILD','CACHE_CAPACITY','CACHE_RESULT',
                            'FINAL_BINDING_CHECK','SOURCE_PREWARM','SOURCE_BUDGET','OWNER_METER_UNAVAILABLE','OWNER_MEMORY_BUDGET',
                            'ADMISSION','ADMISSION_MISSING','ADMISSION_RESERVED','ADMISSION_LOCK_UNAVAILABLE','POLICY','RUNTIME_BINDING','SPLIT_QUERY_ONLY','WORKER_FACTORY',
                            'OWNER_CREATE','EXTERNAL_POLICY','OWNER_START','OWNER_NOT_READY','OWNER_ENTRY','IMPORT','THREAD_START','UNKNOWN')
                        $types=@('ValueError','TypeError','RuntimeError','OSError','FileNotFoundError','PermissionError',
                            'TimeoutError','KeyboardInterrupt','GeneratorExit','CancelledError','FullRuntimeRefused',
                            'FullRuntimeCancellationUnknown','BaseExceptionGroup','ExceptionGroup','LaunchRefused','UNKNOWN')
                        foreach ($reason in $reasons) {
                            foreach ($exceptionType in $types) {
                                $expected='{"authority":"none","exception_type":"'+$exceptionType+'","reason":"'+$reason+
                                    '","schema":"wd.mind-local-owner-start-diagnostic.v1"}'
                                if ($line -ceq $expected -and [int]$Record.DiagnosticCount -lt 2) {
                                    $Record.StartDiagnostic=[pscustomobject]@{schema='wd.mind-local-owner-start-diagnostic.v1';
                                        reason=$reason;exception_type=$exceptionType;authority='none'}
                                    $Record.DiagnosticCount=[int]$Record.DiagnosticCount+1
                                    $matched=$true;break
                                }
                            }
                            if ($matched) { break }
                        }
                        if (-not $matched -and $Record.ContainsKey('WorkerDiagnosticsEnabled') -and $Record.WorkerDiagnosticsEnabled) {
                            $hints=@('arguments','model_pin','offline_environment','reader_mutex','library_import','model_load','serving','UNKNOWN')
                            $codeText=$null
                            try {
                                $decoded=$line | ConvertFrom-Json -ErrorAction Stop
                                $code=$decoded.worker_exit_code
                                if($null -eq $code) {$codeText='null'}
                                elseif(($code -is [int] -or $code -is [long]) -and $code -ge 0 -and $code -le 4294967295) {
                                    $codeText=([long]$code).ToString([Globalization.CultureInfo]::InvariantCulture)
                                }
                            } catch { $codeText=$null }
                            foreach ($reason in $reasons) {
                                foreach ($exceptionType in $types) {
                                    foreach ($hint in $hints) {
                                        if ($null -eq $codeText -or ($hint -cne 'UNKNOWN' -and $codeText -cne 'null') -or
                                            ($hint -ceq 'UNKNOWN' -and $codeText -cne 'null' -and $code -in @(20,21,22,23,24,25,29))) {continue}
                                        $expected='{"authority":"none","exception_type":"'+$exceptionType+'","reason":"'+$reason+
                                            '","schema":"wd.mind-local-owner-start-diagnostic.v2","worker_exit_code":'+$codeText+
                                            ',"worker_exit_stage_hint":"'+$hint+'"}'
                                        if ($line -ceq $expected -and [int]$Record.DiagnosticCount -lt 2) {
                                            $Record.StartDiagnostic=[pscustomobject]@{schema='wd.mind-local-owner-start-diagnostic.v2';
                                                reason=$reason;exception_type=$exceptionType;worker_exit_stage_hint=$hint;
                                                worker_exit_code=$code;authority='none'}
                                            $Record.DiagnosticCount=[int]$Record.DiagnosticCount+1
                                            $matched=$true;break
                                        }
                                    }
                                    if ($matched) { break }
                                }
                                if ($matched) { break }
                            }
                        }
                    }
                    if(-not $matched){throw 'mind_manual_status'}
                } else {
                    if($buffer[$i] -gt 127 -or $Record.Line.Length -ge 1024){throw 'mind_manual_status'}
                    $Record.Line.WriteByte($buffer[$i])
                }
            }
            if($which -ceq 'Out') {
                $Record.OutRead=$Record.Process.StandardOutput.BaseStream.ReadAsync($Record.OutBuffer,0,$Record.OutBuffer.Length)
            } else {
                $Record.ErrRead=$Record.Process.StandardError.BaseStream.ReadAsync($Record.ErrBuffer,0,$Record.ErrBuffer.Length)
            }
        }
        if($Record.Process.HasExited) {
            if($Record.Process.ExitCode -eq 0 -and $Record.OutDone -and $Record.ErrDone -and
               $Record.Line.Length -eq 0 -and $Record.ReportedState -ceq 'STOPPED') {$Record.State='STOPPED'}
            elseif($Record.OutDone -and $Record.ErrDone) {$Record.State='FAILED'}
            else {$Record.State='HOLD'}
        } elseif($Record.Stopping) {$Record.State='HOLD'}
        # A legacy READY may have been buffered before internal close began.
        # The status stream alone cannot establish current readiness.
        elseif($Record.ReportedState -ceq 'READY') {$Record.State='HOLD'}
        elseif($Record.ReportedState -ceq 'HOLD' -or $Record.ReportedState -ceq 'STOPPED') {$Record.State='HOLD'}
        else {$Record.State='STARTING'}
    } catch {
        $Record.State='HOLD'; $Record.Invalid=$true
        if ($Record.ContainsKey('HistoryOwnerBound')) { $Record.HistoryOwnerBound=$false }
        if ($Record.ContainsKey('HistoryOwnerHoldReason')) { $Record.HistoryOwnerHoldReason=$null }
    }
}

function Start-WdMindManualOwner {
    <# Opt-in persistent owner. The creating PowerShell session owns the process;
       closing that session is not claimed to preserve it. No lane identity is authenticated. #>
    [CmdletBinding()]
    param([switch] $Enabled, [Parameter(Mandatory)][string] $BundleRoot, [Parameter(Mandatory)][string] $ExpectedManifestHash,
          [Parameter(Mandatory)][string] $OperatorPolicyPath, [Parameter(Mandatory)][string] $OperatorPolicySha256,
          [Parameter(Mandatory)][string] $OperatorApprovalReferenceSha256,
          [Parameter(Mandatory)][string] $BridgePythonPath,
          [Parameter(Mandatory)][string] $BridgePythonSha256, [switch] $IncludeStartupDiagnostics,
          [switch] $IncludeWorkerStageDiagnostics,
          [switch] $EnableHistoryOwner, [string] $OwnerHistorySha256)
    if (-not $Enabled) { throw 'mind_manual_owner_disabled' }
    if ($IncludeStartupDiagnostics -and $IncludeWorkerStageDiagnostics) { throw 'mind_manual_diagnostics_option' }
    # Both or neither. A digest without the switch, or the switch without a
    # well formed digest, is refused before anything is read.
    if ([bool]$EnableHistoryOwner -ne $PSBoundParameters.ContainsKey('OwnerHistorySha256') -or
        ($EnableHistoryOwner -and $OwnerHistorySha256 -cnotmatch '\A[0-9a-f]{64}\z')) {
        throw 'mind_manual_history_owner_option'
    }
    $historyGrant=if($EnableHistoryOwner){[string]$OwnerHistorySha256}else{''}
    $policy=$null; $record=$null; $handle=$null; $registered=$false; $preflightStage='INPUT'
    try {
        if(-not [IO.Path]::IsPathRooted($BundleRoot) -or $BundleRoot -match '(^|[\\/])\.\.([\\/]|$)' -or
           $OperatorApprovalReferenceSha256 -cnotmatch '\A[0-9a-fA-F]{64}\z' -or
           $BridgePythonSha256 -cnotmatch '\A[0-9a-fA-F]{64}\z'){throw 'input'}
        $root=[IO.Path]::GetFullPath($BundleRoot).TrimEnd('\')
        $manifestPath=Join-Path $root 'deployment-manifest.json'
        $preflightStage='MANIFEST'
        $manifestBytes=Read-WdMindManualPinnedBytes $manifestPath $ExpectedManifestHash 4194304
        $utf8=New-Object Text.UTF8Encoding($false,$true)
        $manifest=$utf8.GetString($manifestBytes).TrimStart([char]0xFEFF)|ConvertFrom-Json -ErrorAction Stop
        if($manifest.schema_version -ne 1 -or $null -eq $manifest.files){throw 'manifest'}
        $preflightStage='POLICY'
        $descriptorName='wd-mind-identifier-policy-approval.json'
        $descriptorPin=$manifest.files.PSObject.Properties[$descriptorName]
        if($null -eq $descriptorPin -or $descriptorPin.Value -isnot [string]){throw 'descriptor'}
        $descriptor=Read-WdMindManualPinnedBytes (Join-Path $root $descriptorName) $descriptorPin.Value 65536
        $expected='{"approval_reference_sha256":"'+$OperatorApprovalReferenceSha256.ToLowerInvariant()+'",'+
            '"identifier_policy_sha256":"'+$OperatorPolicySha256.ToLowerInvariant()+'",'+
            '"schema":"wd.mind-identifier-policy-approval.v1"}'
        if($utf8.GetString($descriptor) -cne $expected){throw 'descriptor'}
        $policy=Read-WdMindManualPinnedBytes $OperatorPolicyPath $OperatorPolicySha256 65536
        $grantName='wd-mind-owner-history.json'
        if($historyGrant) {
            $preflightStage='HISTORY_OWNER'
            # The digest given by the operator must be the manifest's own pin of
            # the grant, and the grant must be the v1 form for this policy and
            # for the history this bundle pins (the manifest pin of
            # wd-mind-history-prefix.json; the policy approval is bound on its
            # own above). Any other schema, a later version included, is refused.
            $historyPin=$manifest.files.PSObject.Properties['wd-mind-history-prefix.json']
            if($null -eq $historyPin -or $historyPin.Value -isnot [string] -or
               $historyPin.Value -cnotmatch '\A[0-9a-fA-F]{64}\z'){throw 'history_pin'}
            $grantPin=$manifest.files.PSObject.Properties[$grantName]
            if($null -eq $grantPin -or $grantPin.Value -isnot [string] -or
               $grantPin.Value.ToLowerInvariant() -cne $historyGrant){throw 'grant_pin'}
            $grantBytes=Read-WdMindManualPinnedBytes (Join-Path $root $grantName) $historyGrant 65536
            # One JSON object and nothing else: the pipeline would unroll a
            # one-element array into its object on PowerShell 7.
            $grantText=$utf8.GetString($grantBytes)
            if($grantText.Length -lt 2 -or $grantText[0] -cne [char]'{' -or
               $grantText.TrimEnd("`r","`n")[-1] -cne [char]'}'){throw 'grant'}
            $grant=$grantText|ConvertFrom-Json -ErrorAction Stop
            if($grant -isnot [Management.Automation.PSCustomObject]){throw 'grant'}
            $grantKeys=@($grant.PSObject.Properties|ForEach-Object{[string]$_.Name}|Sort-Object -CaseSensitive)
            if(($grantKeys -join ',') -cne 'descriptor_sha256,identifier_policy_sha256,refresh,schema' -or
               $grant.schema -isnot [string] -or $grant.schema -cne 'wd.mind-owner-history.v1' -or
               $grant.refresh -isnot [string] -or $grant.refresh -cne 'same_generation_append_only' -or
               $grant.identifier_policy_sha256 -isnot [string] -or
               $grant.identifier_policy_sha256 -cne $OperatorPolicySha256.ToLowerInvariant() -or
               $grant.descriptor_sha256 -isnot [string] -or
               $grant.descriptor_sha256 -cne $historyPin.Value.ToLowerInvariant()){throw 'grant'}
        }
        $preflightStage='HELPER_OR_PYTHON'
        [void](Read-WdMindManualPinnedBytes $BridgePythonPath $BridgePythonSha256 134217728)
        $wrapper=Join-Path $root 'Invoke-WdBridgePython.ps1'
        $helperBytes=$null
        foreach($relative in @('Invoke-WdBridgePython.ps1','Start-WdMindManualOwner.ps1',
                                'tools-bootstrap/tools/wd_mind_runtime_child.py')) {
            $pin=$manifest.files.PSObject.Properties[$relative]
            if($null -eq $pin -or $pin.Value -isnot [string]){throw 'entry'}
            $entryBytes=Read-WdMindManualPinnedBytes (Join-Path $root $relative) $pin.Value 8388608
            if($relative -ceq 'Start-WdMindManualOwner.ps1'){$helperBytes=$entryBytes}
        }
        if($null -eq $helperBytes -or $utf8.GetString($helperBytes).TrimStart([char]0xFEFF) -cne
           $script:WdMindManualOwnerHelperText){throw 'helper_source'}
        $preflightStage='MANIFEST'
        [void](Read-WdMindManualPinnedBytes $manifestPath $ExpectedManifestHash 4194304)
        $preflightStage='POLICY'
        [void](Read-WdMindManualPinnedBytes (Join-Path $root $descriptorName) $descriptorPin.Value 65536)
        if($historyGrant) {
            $preflightStage='HISTORY_OWNER'
            [void](Read-WdMindManualPinnedBytes (Join-Path $root $grantName) $historyGrant 65536)
        }
        $preflightStage='UNKNOWN'
        $wrapperPin=[string]$manifest.files.PSObject.Properties['Invoke-WdBridgePython.ps1'].Value
        $quote={param([string]$v) "'"+$v.Replace("'","''")+"'"}
        $command='$ErrorActionPreference="Stop"; $ProgressPreference="SilentlyContinue"; $f=[IO.File]::OpenRead('+(& $quote $wrapper)+
            ');$s=[Security.Cryptography.SHA256]::Create();try{$h=[BitConverter]::ToString($s.ComputeHash($f)).Replace("-","").ToLowerInvariant()}finally{$f.Dispose();$s.Dispose()}; if($h -cne '+
            (& $quote $wrapperPin.ToLowerInvariant())+' ){exit 2}; & '+(& $quote $wrapper)+
            ' tools/wd_mind_runtime_child.py -VerifyPackage --mind-local-candidate-owner --policy-path '+
            (& $quote ([IO.Path]::GetFullPath($OperatorPolicyPath)))+' --policy-sha256 '+
            (& $quote $OperatorPolicySha256.ToLowerInvariant())+' --approval-reference-sha256 '+
            (& $quote $OperatorApprovalReferenceSha256.ToLowerInvariant())+$(if($IncludeWorkerStageDiagnostics){' --start-diagnostics-v2'}elseif($IncludeStartupDiagnostics){' --start-diagnostics'}else{''})+'; exit $LASTEXITCODE'
        $info=New-Object Diagnostics.ProcessStartInfo
        $shell=if($PSVersionTable.PSEdition -ceq 'Core'){'pwsh.exe'}else{'powershell.exe'}
        $info.FileName=Join-Path $PSHOME $shell
        $info.Arguments='-NoProfile -NonInteractive -EncodedCommand '+[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
        $info.WorkingDirectory=$root; $info.UseShellExecute=$false; $info.CreateNoWindow=$true
        $info.RedirectStandardInput=$true; $info.RedirectStandardOutput=$true; $info.RedirectStandardError=$true
        $environmentAllow=@('SYSTEMROOT','SYSTEMDRIVE','WINDIR','PATH','PATHEXT','TEMP','TMP',
                            'USERPROFILE','LOCALAPPDATA','APPDATA')
        foreach($name in @($info.EnvironmentVariables.Keys)) {
            if($environmentAllow -cnotcontains ([string]$name).ToUpperInvariant()){
                $info.EnvironmentVariables.Remove([string]$name)
            }
        }
        # Never inherited: the child sees the grant digest only when this call
        # carried the switch and the digest, and then exactly the value checked above.
        $info.EnvironmentVariables.Remove('WD_MIND_OWNER_HISTORY_SHA256')
        if($historyGrant){$info.EnvironmentVariables['WD_MIND_OWNER_HISTORY_SHA256']=$historyGrant}
        $info.EnvironmentVariables['PSModulePath']=(Join-Path $PSHOME 'Modules')+';'+
            (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\Modules')
        $info.EnvironmentVariables['WD_REBOOT_EXPECTED_MANIFEST_HASH']=$ExpectedManifestHash.ToUpperInvariant()
        # Explicit caller-provided handshake measurement; not a manifest-approved interpreter identity.
        $info.EnvironmentVariables['WD_BRIDGE_PYTHON_SHA256']=$BridgePythonSha256.ToUpperInvariant()
        $info.EnvironmentVariables['WD_BRIDGE_PYTHON']=[IO.Path]::GetFullPath($BridgePythonPath)
        if(-not (Test-Path variable:global:WdMindManualOwnerRecords)){$global:WdMindManualOwnerRecords=@{}}
        if ($global:WdMindManualOwnerRecords -isnot [hashtable]) { throw 'owner_records' }
        $registry=$global:WdMindManualOwnerRecords
        $token=[Guid]::NewGuid().ToString('N')
        $proc=New-Object Diagnostics.Process; $proc.StartInfo=$info
        $record=@{Process=$proc;Manifest=$ExpectedManifestHash.ToLowerInvariant();State='HOLD';ReportedState='';
            Stopping=$false;Invalid=$false;DiagnosticsEnabled=[bool]($IncludeStartupDiagnostics -or $IncludeWorkerStageDiagnostics);
            WorkerDiagnosticsEnabled=[bool]$IncludeWorkerStageDiagnostics;DiagnosticCount=0;StartDiagnostic=$null;CloseDiagnostic=$null;
            OutBuffer=(New-Object byte[] 4096);ErrBuffer=(New-Object byte[] 4096);Line=(New-Object IO.MemoryStream);
            OutRead=$null;ErrRead=$null;OutDone=$false;ErrDone=$false;
            HistoryOwnerGrant=$historyGrant;HistoryOwnerBound=$false;HistoryOwnerHoldReason=$null}
        $handle=[pscustomobject]@{schema='wd.mind-manual-owner-handle.v1';Token=$token;authority='none'}
        $registry[$token]=$record
        if (-not [object]::ReferenceEquals($global:WdMindManualOwnerRecords,$registry) -or
            -not $registry.ContainsKey($token) -or -not [object]::ReferenceEquals($registry[$token],$record)) {
            throw 'owner_records'
        }
        $registered=$true
        if(-not $proc.Start()){return $handle}
        $record.OutRead=$proc.StandardOutput.BaseStream.ReadAsync($record.OutBuffer,0,$record.OutBuffer.Length)
        $record.ErrRead=$proc.StandardError.BaseStream.ReadAsync($record.ErrBuffer,0,$record.ErrBuffer.Length)
        $record.State='STARTING'
        return $handle
    } catch {
        if($registered -and $null -ne $handle){return $handle}
        if($IncludeStartupDiagnostics -or $IncludeWorkerStageDiagnostics) {
            throw ('mind_manual_owner_refused:' + $preflightStage)
        }
        throw 'mind_manual_owner_refused'
    } finally {
        if($null -ne $policy){[Array]::Clear($policy,0,$policy.Length)}
    }
}

function Get-WdMindManualOwnerStatus {
    [CmdletBinding()] param([Parameter(Mandatory)] $Owner)
    $record=Get-WdMindManualOwnerRecord $Owner
    if(-not $record.Invalid){Update-WdMindManualOwner $record}
    else {
        try { $record.State=if($record.Process.HasExited){'FAILED'}else{'HOLD'} }
        catch { $record.State='HOLD' }
    }
    # What the child stated as the reason of its HOLD after it was bound as history
    # owner; $null in every other case, after any refused line and after any later
    # state except STOPPED. A statement of the child, not a verified cause.
    $holdReason=$null
    if(-not $record.Invalid -and $record.ContainsKey('HistoryOwnerHoldReason') -and
        $null -ne $record.HistoryOwnerHoldReason -and $record.ReportedState -cin @('HOLD','STOPPED')){
        $holdReason=[string]$record.HistoryOwnerHoldReason
    }
    return [pscustomobject]@{schema='wd.mind-manual-owner-status.v1';state=$record.State;
        authority='none';caller_authentication='UNKNOWN';index_refresh=(Get-WdMindManualOwnerIndexRefresh $record);
        HistoryOwnerHoldReason=$holdReason}
}

function Get-WdMindManualOwnerHistoryBinding {
    <# What the child stated about the history owner grant. Not readiness and
       not authentication; child_stated_bound is false until its one bound line
       has arrived in order, and false again after any refused line. #>
    [CmdletBinding()] param([Parameter(Mandatory)] $Owner)
    $record=Get-WdMindManualOwnerRecord $Owner
    if(-not $record.Invalid){Update-WdMindManualOwner $record}
    $requested=[bool]($record.ContainsKey('HistoryOwnerGrant') -and $record.HistoryOwnerGrant)
    # Only while the child still reports STARTING and nothing has closed: a
    # later HOLD, STOPPED, legacy READY, exit or stop request withdraws it.
    $current=$false
    try {
        $current=[bool]($requested -and -not $record.Invalid -and $record.ContainsKey('HistoryOwnerBound') -and
            $record.HistoryOwnerBound -and $record.ReportedState -ceq 'STARTING' -and
            $record.State -ceq 'STARTING' -and -not $record.Stopping -and -not $record.Process.HasExited)
    } catch { $current=$false }
    return [pscustomobject]@{schema='wd.mind-manual-owner-history-binding.v1';requested=$requested;
        child_stated_bound=$current;
        grant_sha256=$(if($requested){[string]$record.HistoryOwnerGrant}else{''});authority='none'}
}

function Get-WdMindManualOwnerStartDiagnostic {
    [CmdletBinding()] param([Parameter(Mandatory)] $Owner)
    $record=Get-WdMindManualOwnerRecord $Owner
    if(-not $record.ContainsKey('DiagnosticsEnabled') -or -not $record.DiagnosticsEnabled){throw 'mind_manual_diagnostics_disabled'}
    if(-not $record.Invalid){Update-WdMindManualOwner $record}
    if($record.Invalid){throw 'mind_manual_status'}
    return $record.StartDiagnostic
}

function Get-WdMindManualOwnerCloseDiagnostic {
    [CmdletBinding()] param([Parameter(Mandatory)] $Owner)
    $record=Get-WdMindManualOwnerRecord $Owner
    if(-not $record.Invalid){Update-WdMindManualOwner $record}
    if($record.Invalid){throw 'mind_manual_status'}
    return $record.CloseDiagnostic
}

function Stop-WdMindManualOwner {
    [CmdletBinding()] param([Parameter(Mandatory)] $Owner)
    $record=Get-WdMindManualOwnerRecord $Owner
    if(-not $record.Invalid){Update-WdMindManualOwner $record}
    if($record.State -in @('STOPPED','FAILED')){return Get-WdMindManualOwnerStatus $Owner}
    if(-not $record.Stopping -and -not $record.Process.HasExited) {
        try {
            $record.Stopping=$true
            $record.Process.StandardInput.Close()
        } catch { $record.Invalid=$true; $record.State='HOLD' }
    }
    return Get-WdMindManualOwnerStatus $Owner
}

