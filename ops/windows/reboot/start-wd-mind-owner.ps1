#requires -Version 5.1
<#
.SYNOPSIS
  The Mind owner window: starts the Mind owner from the installed package and keeps it alive.

.DESCRIPTION
  The ordinary-user fleet launcher (-Auto) opens a Windows Terminal tab that runs this file
  after the fleet restore succeeded, as it does for the worker lanes. Nothing is typed by hand
  (the operator's decision of 2026-12-01: no manual steps at boot).

  The file checks the installed deployment manifest against -ExpectedManifestHash, loads the
  pinned Start-WdMindManualOwner.ps1, and calls Start-WdMindManualOwner with the inputs the
  installed package names:
    - the policy and approval hashes from the pinned wd-mind-identifier-policy-approval.json;
    - the bridge Python and its hash from the manifest's bridge_code_package;
    - the operator's private identifier policy at -OperatorPolicyPath. Its bytes stay outside
      the package; Start-WdMindManualOwner refuses them unless their hash is the approved one.

  The owner is a child of this window, so the window stays open and prints the owner state
  whenever it changes. A ready Mind also shows STARTING: the owner never reports ready on its
  state line. While the owner is in HOLD the window reads its start diagnostic on every check;
  a diagnostic confirms a refused start, so the window asks the owner once to close through
  the cooperative Stop-WdMindManualOwner (no process is terminated). A HOLD with no diagnostic
  stays HOLD and is only reported. A refusal or an owner that ended is printed in red and the
  window exits with a nonzero status, so Windows Terminal keeps the tab. A failure here never
  touches the fleet.

  The operator closes the Mind owner from this window: Q (or Ctrl+C, which this window reads as
  a key instead of dying on it) asks for a confirmation, and Y within 30 seconds sends the same
  cooperative Stop-WdMindManualOwner. The window then stays open, prints every state until the
  owner reports its end, and exits with status 2 after a clean STOPPED, so the tab keeps the
  result on screen. No process is terminated. A start that was refused and already asked to
  close is not relabelled by the key: it still ends as a refusal. Closing the tab itself is
  not this route: the owner's child then loses its control pipe and its status reader at the
  same moment, and nobody sees how the close ended.
#>
[CmdletBinding()]
param(
  [string] $ExpectedManifestHash = '',
  [string] $OperatorPolicyPath = 'C:\Python\wd-mind-identifier-policy.json',
  [ValidateRange(1, 3600)]
  [int] $StatusIntervalSeconds = 60,
  # For tests only: return after this many status checks. 0 watches for as long as the owner lives.
  [ValidateRange(0, 1000000)]
  [int] $MaxStatusChecks = 0,
  # For tests only: the policy a new process gets, instead of reading this machine's. It only
  # decides this window's early refusal; the owner's child still runs under the real policy.
  [ValidateSet('', 'Restricted', 'AllSigned', 'RemoteSigned', 'Unrestricted', 'Bypass')]
  [string] $ChildExecutionPolicyForTest = '',
  # For tests only: the confirmed close request is this file's existence instead of the keyboard.
  [string] $CloseRequestPathForTest = '',
  # For tests only: a test's own single-window name, so a test neither meets nor blocks the real
  # Mind owner window of this computer. Only a name with the test marker is accepted.
  [ValidatePattern('\A(|Local\\WaggleDanceMindOwnerTest-[0-9a-f]{32})\z')]
  [string] $OwnerWindowNameForTest = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Get-WdMindOwnerEntrySha256 {
  # .NET directly, not the built-in file hash command, which a Windows PowerShell 5.1 window
  # that inherits a PowerShell 7 module path cannot load.
  param([Parameter(Mandatory)] [AllowEmptyCollection()] [byte[]] $Bytes)

  $digest = [Security.Cryptography.SHA256]::Create()
  try {
    return [BitConverter]::ToString($digest.ComputeHash($Bytes)).Replace('-', '')
  }
  finally {
    $digest.Dispose()
  }
}

function Read-WdMindOwnerEntryPinned {
  param(
    [Parameter(Mandatory)] [string] $Root,
    [Parameter(Mandatory)] [object] $Manifest,
    [Parameter(Mandatory)] [string] $Name
  )

  $pin = $Manifest.files.PSObject.Properties[$Name]
  if ($null -eq $pin -or [string]$pin.Value -cnotmatch '^[0-9A-Fa-f]{64}$') {
    throw "the installed package does not pin $Name"
  }
  $path = Join-Path $Root $Name
  if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
    throw "the installed package is missing $Name"
  }
  $bytes = [IO.File]::ReadAllBytes($path)
  if ((Get-WdMindOwnerEntrySha256 -Bytes $bytes) -cne ([string]$pin.Value).ToUpperInvariant()) {
    throw "bundle integrity mismatch: $Name"
  }
  return , $bytes
}

function Get-WdMindOwnerChildExecutionPolicy {
  # Start-WdMindManualOwner starts its child shell with a narrowed environment, so the child does
  # not inherit this window's -ExecutionPolicy Bypass: it runs under the machine and user
  # policy of this PowerShell edition, the same policy a hand-typed start ran under.
  # The policy command is loaded from this edition's own $PSHOME, never through the inherited
  # module path: a Windows PowerShell 5.1 tab may inherit a PowerShell 7 module path, through
  # which 5.1 cannot load it (the Get-FileHash miss of 2026-11-30).
  $security = Import-Module -PassThru -Force -ErrorAction Stop `
    (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1')
  $read = $security.ExportedCommands['Get-ExecutionPolicy']
  if ($null -eq $read) { throw 'this PowerShell has no execution policy command in its own home' }
  foreach ($scope in @('MachinePolicy', 'UserPolicy', 'CurrentUser', 'LocalMachine')) {
    $policy = [string](& $read -Scope $scope)
    if ($policy -cne 'Undefined') { return $policy }
  }
  if ($PSVersionTable.PSEdition -ceq 'Core') { return 'RemoteSigned' }
  return 'Restricted'
}

function Test-WdMindOwnerCloseRequested {
  # True only after the operator's own confirmed request: Q or Ctrl+C, then Y within 30 seconds.
  # Any other answer, or none, keeps the owner running. Never blocks longer than the answer wait.
  param(
    [AllowEmptyString()] [string] $TestPath,
    # A close was already requested (by the operator, or by this window after a refused start).
    [bool] $AlreadyClosing
  )

  if ($TestPath) {
    return ((-not $AlreadyClosing) -and (Test-Path -LiteralPath $TestPath -PathType Leaf))
  }
  if (-not $script:WdMindOwnerKeyboard) {
    return $false
  }
  try {
    $asked = $false
    while ([Console]::KeyAvailable) {
      $key = [Console]::ReadKey($true)
      if ($key.Key -eq [ConsoleKey]::Q -or
        ($key.Key -eq [ConsoleKey]::C -and ($key.Modifiers -band [ConsoleModifiers]::Control))) {
        $asked = $true
      }
    }
    if (-not $asked) {
      return $false
    }
    if ($AlreadyClosing) {
      Write-Host 'The close was already requested. This window is waiting for the owner to end.'
      return $false
    }
    # Keys that travel with the request (a paste, a held key) are not an answer to a question
    # that is not on screen yet: they are dropped first. Every key pressed after the question
    # appears counts, so a quick Y is not lost.
    Start-Sleep -Milliseconds 300
    while ([Console]::KeyAvailable) {
      [void][Console]::ReadKey($true)
    }
    Write-Host 'Close the Mind owner? Press Y within 30 seconds to close it. Any other key keeps it running.' -ForegroundColor Yellow
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    while ([DateTime]::UtcNow -lt $deadline) {
      if ([Console]::KeyAvailable) {
        $answer = [Console]::ReadKey($true)
        # A plain Y only: Ctrl+Y or Alt+Y is not a confirmation.
        if ($answer.Key -eq [ConsoleKey]::Y -and
          -not ($answer.Modifiers -band ([ConsoleModifiers]::Control -bor [ConsoleModifiers]::Alt))) {
          return $true
        }
        break
      }
      Start-Sleep -Milliseconds 100
    }
    Write-Host 'The Mind owner keeps running.'
    return $false
  }
  catch {
    # A console that stops answering must not end this window under the owner (that would close
    # the owner with no confirmation). The key is switched off and the owner keeps running.
    $script:WdMindOwnerKeyboard = $false
    Write-Host 'The close key stopped working in this window. The Mind owner keeps running.' -ForegroundColor Yellow
    return $false
  }
}

$hold = $null
$script:WdMindOwnerKeyboard = $false
try {
  $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
  if (([Security.Principal.WindowsPrincipal]::new($identity)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'the Mind owner runs only in an ordinary, non-elevated window'
  }

  $anchor = $ExpectedManifestHash
  if (-not $anchor) {
    $anchor = [string][Environment]::GetEnvironmentVariable('WD_REBOOT_EXPECTED_MANIFEST_HASH', 'Process')
  }
  if ($anchor -cnotmatch '^[0-9A-Fa-f]{64}$') {
    throw 'the deployment manifest is not externally anchored'
  }
  $root = $PSScriptRoot
  $manifestPath = Join-Path $root 'deployment-manifest.json'
  if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw 'the Mind owner starts only from an installed package: deployment-manifest.json is missing'
  }
  $manifestBytes = [IO.File]::ReadAllBytes($manifestPath)
  if ((Get-WdMindOwnerEntrySha256 -Bytes $manifestBytes) -cne $anchor.ToUpperInvariant()) {
    throw 'the deployment manifest is not externally anchored'
  }
  $utf8 = New-Object Text.UTF8Encoding($false, $true)
  $manifest = $utf8.GetString($manifestBytes).TrimStart([char]0xFEFF) | ConvertFrom-Json -ErrorAction Stop
  if ($null -eq $manifest.PSObject.Properties['files']) {
    throw 'the deployment manifest has no file hashes'
  }
  [void](Read-WdMindOwnerEntryPinned -Root $root -Manifest $manifest -Name 'start-wd-mind-owner.ps1')

  # An installed bundle's anchored manifest names its source commit, and its folder is named by
  # that 40-character commit. With either sign the two close-test switches are refused, so the
  # unconfirmed close request and a second window name stay out of the real Mind owner's package.
  # The manifest sign does not depend on the path the package was reached by.
  if (($CloseRequestPathForTest -or $OwnerWindowNameForTest) -and (
      $null -ne $manifest.PSObject.Properties['source_commit'] -or
      (Split-Path -Leaf $root) -match '\A[0-9a-fA-F]{40}\z')) {
    throw 'the test-only switches are refused in an installed bundle'
  }

  # The policy path is fixed: an absolute .json path, no parent steps. Its bytes are checked
  # against the approved hash by Start-WdMindManualOwner, which also refuses a reparse point.
  if (
    -not [IO.Path]::IsPathRooted($OperatorPolicyPath) -or
    $OperatorPolicyPath -match '(^|[\\/])\.\.([\\/]|$)' -or
    $OperatorPolicyPath -cnotmatch '\.json$'
  ) {
    throw 'the policy path must be an absolute .json path'
  }
  if (-not (Test-Path -LiteralPath $OperatorPolicyPath -PathType Leaf)) {
    throw "the private identifier policy is missing: $OperatorPolicyPath"
  }

  $descriptor = $utf8.GetString(
    (Read-WdMindOwnerEntryPinned -Root $root -Manifest $manifest -Name 'wd-mind-identifier-policy-approval.json')
  ) | ConvertFrom-Json -ErrorAction Stop
  $policySha = [string]$descriptor.identifier_policy_sha256
  $approvalSha = [string]$descriptor.approval_reference_sha256
  if ($policySha -cnotmatch '^[0-9a-f]{64}$' -or $approvalSha -cnotmatch '^[0-9a-f]{64}$') {
    throw 'the installed policy approval names no hashes'
  }
  $package = $manifest.PSObject.Properties['bridge_code_package']
  if ($null -eq $package) {
    throw 'the deployment manifest names no bridge Python'
  }
  $python = [string]$package.Value.python_executable
  $pythonSha = [string]$package.Value.python_executable_sha256
  if (-not $python -or $pythonSha -cnotmatch '^[0-9A-Fa-f]{64}$') {
    throw 'the deployment manifest names no bridge Python'
  }

  # Loaded exactly as pinned: Start-WdMindManualOwner compares its own source with these bytes.
  # Read before the policy check, so a changed helper is named as such on any machine.
  $helper = Read-WdMindOwnerEntryPinned -Root $root -Manifest $manifest -Name 'Start-WdMindManualOwner.ps1'

  # Only an explicitly packaged v4 grant requests the history owner. The
  # manual helper and child independently bind it to the policy and prefix.
  $historyOptions = @{}
  $grantName = 'wd-mind-owner-history.json'
  if ($null -ne $manifest.files.PSObject.Properties[$grantName]) {
    foreach ($name in @($grantName, 'wd-mind-history-prefix.json')) {
      $item = Get-Item -LiteralPath (Join-Path $root $name) -Force -ErrorAction Stop
      if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
          $item.Length -gt 4096) { throw "the installed package has an invalid $name" }
      $checked = Read-WdMindOwnerEntryPinned -Root $root -Manifest $manifest -Name $name
      if ($name -ceq $grantName) {
        $historyOptions.OwnerHistorySha256 = (Get-WdMindOwnerEntrySha256 -Bytes $checked).ToLowerInvariant()
      }
    }
    $historyOptions.EnableHistoryOwner = $true
  }

  $childPolicy = $ChildExecutionPolicyForTest
  if (-not $childPolicy) {
    $childPolicy = Get-WdMindOwnerChildExecutionPolicy
  }
  if (@('Restricted', 'AllSigned') -ccontains $childPolicy) {
    throw ("the PowerShell execution policy for a new process is $childPolicy, so the Mind owner's child " +
      'cannot run its pinned wrapper script (it needs RemoteSigned, Unrestricted or Bypass)')
  }

  $created = $false
  $windowName = 'Local\WaggleDanceMindOwner'
  if ($OwnerWindowNameForTest) {
    $windowName = $OwnerWindowNameForTest
  }
  $hold = [Threading.Mutex]::new($false, $windowName, [ref]$created)
  if (-not $created) {
    throw 'a Mind owner window is already open'
  }

  . ([scriptblock]::Create($utf8.GetString($helper).TrimStart([char]0xFEFF)))

  Write-Host ('{0:u} Mind owner: starting from {1}' -f [DateTime]::UtcNow, $root) -ForegroundColor Cyan
  $owner = Start-WdMindManualOwner -Enabled -BundleRoot $root -ExpectedManifestHash $anchor `
    -OperatorPolicyPath $OperatorPolicyPath -OperatorPolicySha256 $policySha `
    -OperatorApprovalReferenceSha256 $approvalSha -BridgePythonPath $python `
    -BridgePythonSha256 $pythonSha -IncludeStartupDiagnostics @historyOptions
  Write-Host 'A ready Mind also shows STARTING: the owner never reports ready on its state line.'
  Write-Host 'Keep this window open: the Mind owner lives as long as this window.'

  # The close key needs a real keyboard. Ctrl+C becomes a key, so it asks instead of ending this
  # window under the owner. A window without a console (a test, a redirected run) has no key.
  if (-not $CloseRequestPathForTest) {
    try {
      if (-not [Console]::IsInputRedirected) {
        [Console]::TreatControlCAsInput = $true
        $script:WdMindOwnerKeyboard = $true
      }
    }
    catch {
      $script:WdMindOwnerKeyboard = $false
    }
  }
  if ($script:WdMindOwnerKeyboard) {
    Write-Host 'To close the Mind owner, press Q here and confirm with Y. Do not close the window itself.'
  }

  $last = ''
  $lastDiagnostic = ''
  $lastBinding = ''
  $rebindReported = $false
  $lastClose = ''
  $closeRequested = $false
  $operatorClose = $false
  $checks = 0
  while ($true) {
    $observed = Get-WdMindManualOwnerStatus -Owner $owner
    $state = [string]$observed.state
    if ($historyOptions.Count -and -not $rebindReported -and
        $null -ne $observed.PSObject.Properties['HistoryOwnerHoldReason'] -and
        $observed.HistoryOwnerHoldReason -is [string] -and
        $observed.HistoryOwnerHoldReason -ceq 'OWNER_REBIND_REQUIRED') {
      Write-Host '  OWNER_REBIND_REQUIRED. Check the history and its pinned grant before restarting.' -ForegroundColor Yellow
      $rebindReported = $true
    }
    if ($state -cne $last) {
      Write-Host ('{0:u} Mind owner: {1}' -f [DateTime]::UtcNow, $state)
      $last = $state
    }
    if ($historyOptions.Count -and $state -ceq 'STARTING') {
      $binding = Get-WdMindManualOwnerHistoryBinding -Owner $owner
      $detail = if ($binding.child_stated_bound -is [bool] -and $binding.child_stated_bound) {
        'child reports history binding (no readiness claim)'
      } else {
        'history binding unconfirmed'
      }
      if ($detail -cne $lastBinding) {
        Write-Host ('{0:u} Mind owner: {1}' -f [DateTime]::UtcNow, $detail)
        $lastBinding = $detail
      }
    } else { $lastBinding = '' }
    if ($state -ceq 'HOLD') {
      $diagnostic = $null
      try { $diagnostic = Get-WdMindManualOwnerStartDiagnostic -Owner $owner } catch { $diagnostic = $null }
      if ($null -ne $diagnostic) {
        $text = $diagnostic | ConvertTo-Json -Compress -Depth 4
        if ($text -cne $lastDiagnostic) {
          Write-Host ('  start diagnostic: ' + $text) -ForegroundColor Yellow
          $lastDiagnostic = $text
        }
        if (-not $closeRequested) {
          Write-Host '  The Mind owner refused its start; asking it to close (cooperative; no process is terminated).' -ForegroundColor Yellow
          [void](Stop-WdMindManualOwner -Owner $owner)
          $closeRequested = $true
        }
      }
    }
    if ($operatorClose -or @('STOPPED', 'FAILED') -ccontains $state) {
      # During a requested close the diagnostic is shown as soon as the owner writes it.
      $close = $null
      $text = ''
      try {
        $close = Get-WdMindManualOwnerCloseDiagnostic -Owner $owner
        if ($null -ne $close) { $text = [string]($close | ConvertTo-Json -Compress -Depth 4) }
      }
      catch { $close = $null }
      if ($null -ne $close -and $text) {
        if ($text -cne $lastClose) {
          Write-Host ('  close diagnostic: ' + $text)
          $lastClose = $text
        }
      }
    }
    if (@('STOPPED', 'FAILED') -ccontains $state) {
      if ($operatorClose -and $state -ceq 'STOPPED') {
        Write-Host ('{0:u} Mind owner: closed at your request (STOPPED). This window can be closed now.' -f [DateTime]::UtcNow) -ForegroundColor Green
        exit 2
      }
      throw "the Mind owner ended ($state)"
    }
    $checks++
    if ($MaxStatusChecks -gt 0 -and $checks -ge $MaxStatusChecks) {
      return
    }
    # Wait for the next status check in short steps, so a close request is seen within a second.
    # After the request the state is read every second until the owner reports its end.
    $waitSeconds = $StatusIntervalSeconds
    if ($operatorClose) { $waitSeconds = 1 }
    $waitUntil = [DateTime]::UtcNow.AddSeconds($waitSeconds)
    while ([DateTime]::UtcNow -lt $waitUntil) {
      # Not after this window already asked a refused start to close: that end stays a refusal,
      # and the key then only says that the close is already under way.
      if (Test-WdMindOwnerCloseRequested -TestPath $CloseRequestPathForTest -AlreadyClosing $closeRequested) {
        $operatorClose = $true
        $closeRequested = $true
        Write-Host ('{0:u} Mind owner: closing at your request (cooperative; no process is terminated).' -f [DateTime]::UtcNow) -ForegroundColor Yellow
        Write-Host '  Keep this window open until it reports the end. A build in progress can keep the owner busy for a while.'
        Write-Host '  While the owner is closing its state reads HOLD. That is normal, not a fault.'
        [void](Stop-WdMindManualOwner -Owner $owner)
        break
      }
      Start-Sleep -Milliseconds 250
    }
  }
}
catch {
  Write-Host ('Mind owner: NOT running. {0}' -f $_.Exception.Message) -ForegroundColor Red
  exit 1
}
finally {
  if ($script:WdMindOwnerKeyboard) {
    # Ctrl+C is given back to the console this window ran in.
    try { [Console]::TreatControlCAsInput = $false } catch { $script:WdMindOwnerKeyboard = $false }
  }
  if ($null -ne $hold) {
    $hold.Dispose()
  }
}
