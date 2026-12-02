#requires -Version 5.1
<#
.SYNOPSIS
  Prepares this window for one worker lane of the fleet (Grok Build or Antigravity).

.DESCRIPTION
  The ordinary-user fleet launcher opens a Windows Terminal tab that runs this file with
  -Agent <worker lane>. The file checks the worker lane library against the installed
  deployment manifest, loads it, and hands over to Start-WdWorkerLane. See WdWorkerLanes.ps1
  for what a worker lane is and is not.

  It runs only from an installed package: without a deployment manifest that matches
  -ExpectedManifestHash (or WD_REBOOT_EXPECTED_MANIFEST_HASH) it refuses, and it never falls
  back to a copy in a repository checkout.
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory)]
  [ValidatePattern('^[a-z][a-z0-9-]{1,32}$')]
  [string] $Agent,
  [string] $ExpectedManifestHash = '',
  [string] $RunId = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Get-WdWorkerLaneEntryFileHash {
  # .NET directly, not the built-in file hash command: in Windows PowerShell 5.1 that one is a
  # script-module function, and a window that inherits a PowerShell 7 module path cannot load
  # it. Nothing this file checks may depend on a module path.
  param([Parameter(Mandatory)] [string] $Path)

  $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
  try {
    $digest = [Security.Cryptography.SHA256]::Create()
    try {
      return [BitConverter]::ToString($digest.ComputeHash($stream)).Replace('-', '')
    }
    finally {
      $digest.Dispose()
    }
  }
  finally {
    $stream.Dispose()
  }
}

try {
  $anchor = $ExpectedManifestHash
  if (-not $anchor) {
    $anchor = [string][Environment]::GetEnvironmentVariable('WD_REBOOT_EXPECTED_MANIFEST_HASH', 'Process')
  }
  if ($anchor -cnotmatch '^[0-9A-Fa-f]{64}$') {
    throw 'worker lane deployment manifest is not externally anchored'
  }
  $manifestPath = Join-Path $PSScriptRoot 'deployment-manifest.json'
  $library = Join-Path $PSScriptRoot 'WdWorkerLanes.ps1'
  if (
    -not (Test-Path -LiteralPath $manifestPath -PathType Leaf) -or
    (Get-WdWorkerLaneEntryFileHash -Path $manifestPath) -cne $anchor.ToUpperInvariant()
  ) {
    throw 'worker lane deployment manifest is not externally anchored'
  }
  $pinned = (Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop).
    files.PSObject.Properties['WdWorkerLanes.ps1']
  if (
    $null -eq $pinned -or
    -not (Test-Path -LiteralPath $library -PathType Leaf) -or
    (Get-WdWorkerLaneEntryFileHash -Path $library) -cne ([string]$pinned.Value).ToUpperInvariant()
  ) {
    throw 'worker lane bundle integrity mismatch: WdWorkerLanes.ps1'
  }
  . $library

  # A plain statement on purpose: the lane's program owns this window, so nothing here may
  # capture its output.
  Start-WdWorkerLane -BundleRoot $PSScriptRoot -ExpectedManifestHash $anchor -Agent $Agent -RunId $RunId
}
catch {
  $message = [string]$_.Exception.Message
  # The lane's program ran and failed: say so, and hand its status on as the window's own,
  # so Windows Terminal reports the failure instead of closing the tab as a clean exit.
  if ($message -cmatch '^worker lane program ended with exit code (-?[0-9]+): ') {
    Write-Host ("Worker lane {0}: {1}" -f $Agent, $message) -ForegroundColor Red
    $status = [int]$Matches[1]
    if ($status -eq 0) { $status = 1 }
    exit $status
  }
  Write-Host ("Worker lane {0}: this window is NOT prepared. {1}" -f $Agent, $message) `
    -ForegroundColor Red
  Write-Host 'Start no agent program in this window.' -ForegroundColor Red
  exit 1
}
