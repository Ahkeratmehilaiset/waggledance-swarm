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
  [string] $ChildExecutionPolicyForTest = ''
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

$hold = $null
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

  $childPolicy = $ChildExecutionPolicyForTest
  if (-not $childPolicy) {
    $childPolicy = Get-WdMindOwnerChildExecutionPolicy
  }
  if (@('Restricted', 'AllSigned') -ccontains $childPolicy) {
    throw ("the PowerShell execution policy for a new process is $childPolicy, so the Mind owner's child " +
      'cannot run its pinned wrapper script (it needs RemoteSigned, Unrestricted or Bypass)')
  }

  $created = $false
  $hold = [Threading.Mutex]::new($false, 'Local\WaggleDanceMindOwner', [ref]$created)
  if (-not $created) {
    throw 'a Mind owner window is already open'
  }

  . ([scriptblock]::Create($utf8.GetString($helper).TrimStart([char]0xFEFF)))

  Write-Host ('{0:u} Mind owner: starting from {1}' -f [DateTime]::UtcNow, $root) -ForegroundColor Cyan
  $owner = Start-WdMindManualOwner -Enabled -BundleRoot $root -ExpectedManifestHash $anchor `
    -OperatorPolicyPath $OperatorPolicyPath -OperatorPolicySha256 $policySha `
    -OperatorApprovalReferenceSha256 $approvalSha -BridgePythonPath $python `
    -BridgePythonSha256 $pythonSha -IncludeStartupDiagnostics
  Write-Host 'A ready Mind also shows STARTING: the owner never reports ready on its state line.'
  Write-Host 'Keep this window open: the Mind owner lives as long as this window.'

  $last = ''
  $lastDiagnostic = ''
  $closeRequested = $false
  $checks = 0
  while ($true) {
    $state = [string](Get-WdMindManualOwnerStatus -Owner $owner).state
    if ($state -cne $last) {
      Write-Host ('{0:u} Mind owner: {1}' -f [DateTime]::UtcNow, $state)
      $last = $state
    }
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
    if (@('STOPPED', 'FAILED') -ccontains $state) {
      $close = Get-WdMindManualOwnerCloseDiagnostic -Owner $owner
      if ($null -ne $close) {
        Write-Host ('  close diagnostic: ' + ($close | ConvertTo-Json -Compress -Depth 4))
      }
      throw "the Mind owner ended ($state)"
    }
    $checks++
    if ($MaxStatusChecks -gt 0 -and $checks -ge $MaxStatusChecks) {
      return
    }
    Start-Sleep -Seconds $StatusIntervalSeconds
  }
}
catch {
  Write-Host ('Mind owner: NOT running. {0}' -f $_.Exception.Message) -ForegroundColor Red
  exit 1
}
finally {
  if ($null -ne $hold) {
    $hold.Dispose()
  }
}
