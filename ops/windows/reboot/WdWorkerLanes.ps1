<#
.SYNOPSIS
    Optional worker lanes of the fleet: Grok Build and Antigravity in their own windows.

.DESCRIPTION
    Dot-source only. A worker lane has a bridge identity, its own worktree and an installed
    role file. It can read Mind when its installed configuration grants mind_read. It has
    no vote, no review slot, no merge and no wake watcher, and
    nothing in the fleet waits for it. wd-fleet.json and start-wd-agent.ps1 know nothing about
    worker lanes; this file only reads shared paths from the pinned fleet manifest.

    Open-WdWorkerLanes is called by the ordinary-user fleet launcher after the core restore
    succeeded. It asks Windows Terminal for one tab per worker lane and returns one line per
    lane. A lane that cannot open is named in its line; that never fails the fleet start.
    A returned line says a window was requested, never that a lane is prepared or running:
    the window reports that itself.

    Start-WdWorkerLane runs in such a tab (through start-wd-worker-lane.ps1). It binds the
    bridge identity from the pinned package, names the installed role file in
    WD_AGENT_PROMPT_FILE and sets the lane name for git. A lane with start=launcher then runs
    its program in the window. A lane with start=operator stays a prepared shell: the
    operator types the program name himself, and the lane is reported as waiting, never as
    ready.

    Every file read here is checked against the installed deployment manifest, and that
    manifest must match the hash the caller hands in. A mismatch refuses; there is no
    fallback to a copy in a repository checkout. While wd-worker-lanes.json says
    enabled=false, nothing opens and nothing starts.

    Processes, the terminal, the bridge bootstrap and the "is this lane open" probe are
    injected ports, so fakes prove every refusal without a window or a vendor program.
#>

function Get-WdWorkerSha256 {
    param([Parameter(Mandatory)] [AllowEmptyCollection()] [byte[]] $Bytes)

    $digest = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($digest.ComputeHash($Bytes)).Replace('-', '')
    }
    finally {
        $digest.Dispose()
    }
}

function ConvertFrom-WdWorkerJsonBytes {
    param([Parameter(Mandatory)] [AllowEmptyCollection()] [byte[]] $Bytes)

    return [Text.Encoding]::UTF8.GetString($Bytes).TrimStart([char]0xFEFF) |
        ConvertFrom-Json -ErrorAction Stop
}

function Read-WdWorkerPinnedBytes {
    # Returns the bytes that were hashed, so the caller parses exactly what the package pins.
    param(
        [Parameter(Mandatory)] [string] $BundleRoot,
        [Parameter(Mandatory)] [object] $Deployment,
        [Parameter(Mandatory)] [string] $RelativeName
    )

    $property = $Deployment.files.PSObject.Properties[$RelativeName]
    if ($null -eq $property -or [string]$property.Value -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw "worker lane bundle does not pin: $RelativeName"
    }
    $path = Join-Path $BundleRoot $RelativeName.Replace('/', [IO.Path]::DirectorySeparatorChar)
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "worker lane bundle file is missing: $RelativeName"
    }
    if (([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "worker lane bundle file is a reparse point: $RelativeName"
    }
    $bytes = [IO.File]::ReadAllBytes($path)
    if ((Get-WdWorkerSha256 -Bytes $bytes) -cne ([string]$property.Value).ToUpperInvariant()) {
        throw "worker lane bundle integrity mismatch: $RelativeName"
    }
    return , $bytes
}

function Get-WdWorkerLaneBundle {
    # Reads and checks the installed package. Throws on any mismatch; never repairs.
    param(
        [Parameter(Mandatory)] [string] $BundleRoot,
        [AllowEmptyString()] [string] $ExpectedManifestHash = ''
    )

    if ($ExpectedManifestHash -cnotmatch '^[0-9A-Fa-f]{64}$') {
        throw 'worker lane deployment manifest is not externally anchored'
    }
    $manifestPath = Join-Path $BundleRoot 'deployment-manifest.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw 'worker lanes start only from an installed package: deployment-manifest.json is missing'
    }
    $manifestBytes = [IO.File]::ReadAllBytes($manifestPath)
    if ((Get-WdWorkerSha256 -Bytes $manifestBytes) -cne $ExpectedManifestHash.ToUpperInvariant()) {
        throw 'worker lane deployment manifest is not externally anchored'
    }
    $deployment = ConvertFrom-WdWorkerJsonBytes -Bytes $manifestBytes
    if ($null -eq $deployment.PSObject.Properties['files']) {
        throw 'worker lane deployment manifest has no file hashes'
    }
    foreach ($name in @('WdWorkerLanes.ps1', 'start-wd-worker-lane.ps1')) {
        [void](Read-WdWorkerPinnedBytes -BundleRoot $BundleRoot -Deployment $deployment -RelativeName $name)
    }
    $config = ConvertFrom-WdWorkerJsonBytes -Bytes (
        Read-WdWorkerPinnedBytes -BundleRoot $BundleRoot -Deployment $deployment -RelativeName 'wd-worker-lanes.json'
    )
    $fleet = ConvertFrom-WdWorkerJsonBytes -Bytes (
        Read-WdWorkerPinnedBytes -BundleRoot $BundleRoot -Deployment $deployment -RelativeName 'wd-fleet.json'
    )

    $enabled = $config.PSObject.Properties['enabled']
    if (
        [string]$config.schema -cne 'wd.worker-lanes.v1' -or
        $null -eq $enabled -or $enabled.Value -isnot [bool]
    ) {
        throw 'unsupported worker lane configuration'
    }
    $fleetAgents = @($fleet.lanes | ForEach-Object { [string]$_.agent })
    $lanes = @($config.lanes)
    if ($lanes.Count -eq 0) {
        throw 'worker lane configuration names no lane'
    }
    $seen = @{}
    foreach ($lane in $lanes) {
        $agent = [string]$lane.agent
        if ($agent -cnotmatch '^[a-z][a-z0-9-]{1,32}$' -or $seen.ContainsKey($agent)) {
            throw "worker lane configuration has a malformed or repeated lane name: $agent"
        }
        $seen[$agent] = $true
        if ($fleetAgents -ccontains $agent) {
            throw "worker lane name belongs to a fleet lane: $agent"
        }
        $worktree = [string]$lane.worktree
        if (
            [string]$lane.agent_uuid -cnotmatch
                '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' -or
            [string]$lane.role -cne 'worker' -or
            @('launcher', 'operator') -cnotcontains [string]$lane.start -or
            [string]$lane.cli -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$' -or
            [string]$lane.role_file -cne ('wd-worker-role-{0}.md' -f $agent) -or
            -not ($worktree -cmatch '^[A-Za-z]:[\\/]' -or [IO.Path]::IsPathRooted($worktree)) -or
            @($worktree -split '[\\/]')[-1] -cne $agent
        ) {
            throw "worker lane configuration is malformed for $agent"
        }
        foreach ($variable in @($lane.environment.PSObject.Properties)) {
            if (
                [string]$variable.Name -cnotmatch '^[A-Z][A-Z0-9_]{1,63}$' -or
                [string]$variable.Name -cmatch '^(AGENT_BRIDGE_|WD_|GIT_)' -or
                $variable.Value -isnot [string]
            ) {
                throw "worker lane configuration sets a refused variable for $agent"
            }
        }
        foreach ($argument in @($lane.arguments)) {
            # Windows PowerShell 5.1 does not escape a double quote for a native program, drops
            # an empty argument, and lets a final backslash swallow the closing quote.
            if (
                $argument -isnot [string] -or $argument.Length -eq 0 -or
                $argument.Contains('"') -or $argument.EndsWith('\')
            ) {
                throw "worker lane configuration has a refused program argument for $agent"
            }
        }
        # An operator-started lane's arguments are only printed for him to type; no fleet code
        # runs them. They are plain options, plus the one fixed first message.
        if ([string]$lane.start -ceq 'operator') {
            $printed = @($lane.arguments | ForEach-Object { [string]$_ })
            for ($index = 0; $index -lt $printed.Count; $index++) {
                if (
                    $printed[$index] -ceq '--prompt-interactive' -and ($index + 1) -lt $printed.Count -and
                    $printed[$index + 1] -ceq (Get-WdWorkerOperatorFirstPrompt)
                ) {
                    $index++
                    continue
                }
                if ($printed[$index] -cnotmatch '^--[a-z][a-z0-9-]{1,63}$' -or $printed[$index] -ceq '--prompt-interactive') {
                    throw "worker lane configuration gives a refused option to an operator-started lane: $agent"
                }
            }
        }
    }

    return [pscustomobject]@{
        root          = $BundleRoot
        manifest_hash = $ExpectedManifestHash.ToUpperInvariant()
        deployment    = $deployment
        fleet         = $fleet
        enabled       = [bool]$enabled.Value
        lanes         = $lanes
    }
}

function Get-WdWorkerRolePath {
    # The installed, pinned role file of one lane. A changed or missing file refuses.
    param(
        [Parameter(Mandatory)] [object] $Bundle,
        [Parameter(Mandatory)] [object] $Lane
    )

    $name = [string]$Lane.role_file
    [void](Read-WdWorkerPinnedBytes `
            -BundleRoot ([string]$Bundle.root) -Deployment $Bundle.deployment -RelativeName $name)
    return (Join-Path ([string]$Bundle.root) $name)
}

function Get-WdWorkerLaneMutexName {
    param([Parameter(Mandatory)] [string] $Agent)
    return ('Local\WaggleDanceWorkerLane.' + $Agent)
}

function Get-WdWorkerOperatorFirstPrompt {
    # The one first message an operator-started lane may carry on its printed line: the same
    # words as the last argument of the Grok lane's launch line.
    return 'Read the file that the environment variable WD_AGENT_PROMPT_FILE names and follow it. Then check the bridge once, as that file says.'
}

function Get-WdWorkerLanePorts {
    param([hashtable] $Override = @{})

    $ports = @{
        ResolveApplication = {
            param([string] $Name)
            $found = @(Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue)
            if ($found.Count -gt 0) { return [string]$found[0].Source }
            return ''
        }
        # A lane window holds a named kernel object for as long as its process lives.
        TestLaneOpen       = {
            param([string] $Agent)
            $existing = $null
            if ([Threading.Mutex]::TryOpenExisting((Get-WdWorkerLaneMutexName -Agent $Agent), [ref]$existing)) {
                $existing.Dispose()
                return $true
            }
            return $false
        }
        HoldLane           = {
            param([string] $Agent)
            $created = $false
            $mutex = [Threading.Mutex]::new($false, (Get-WdWorkerLaneMutexName -Agent $Agent), [ref]$created)
            if (-not $created) {
                $mutex.Dispose()
                return $false
            }
            $global:WdWorkerLaneHold = $mutex
            return $true
        }
        StartTab           = {
            param([string] $Terminal, [string] $CommandLine)
            [void](Start-Process -FilePath $Terminal -ArgumentList $CommandLine)
        }
        InitializeBridge   = {
            param([object] $Bundle, [object] $Lane, [string] $RunId)
            Initialize-WdWorkerLaneBridge -Bundle $Bundle -Lane $Lane -RunId $RunId
        }
        InvokeProgram      = {
            param([string] $Path, [string[]] $Arguments)
            & $Path @Arguments
        }
    }
    foreach ($key in @($Override.Keys)) {
        if (-not $ports.ContainsKey([string]$key)) {
            throw "unknown worker lane port: $key"
        }
        $ports[[string]$key] = $Override[$key]
    }
    return $ports
}

function Join-WdWorkerTerminalArguments {
    # Same quoting as Join-WdTerminalArguments in start-wd-all.ps1; a test keeps them equal.
    param([Parameter(Mandatory)] [string[]] $Arguments)

    $quoted = foreach ($argument in $Arguments) {
        # Terminal handles its own command delimiters after Windows splits argv.
        $value = $argument.Replace(';', '\;')
        if ($value.Length -gt 0 -and $value -notmatch '[\s"]') { $value; continue }

        # Preserve backslashes before a literal quote or the closing delimiter.
        $escaped = [regex]::Replace($value, '(\\*)"', '$1$1\"')
        $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
        '"' + $escaped + '"'
    }
    return ($quoted -join ' ')
}

function Open-WdWorkerLanes {
    # One line per lane. Throws only when the installed package does not verify.
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string] $BundleRoot,
        [AllowEmptyString()] [string] $ExpectedManifestHash = '',
        [Parameter(Mandatory)] [string] $HostPath,
        [switch] $DryRun,
        [hashtable] $Ports = @{}
    )

    $ErrorActionPreference = 'Stop'
    $port = Get-WdWorkerLanePorts -Override $Ports
    $bundle = Get-WdWorkerLaneBundle -BundleRoot $BundleRoot -ExpectedManifestHash $ExpectedManifestHash
    if (-not $bundle.enabled) {
        return @('Worker lanes: not enabled in this installed package; none opened.')
    }
    foreach ($lane in $bundle.lanes) {
        [void](Get-WdWorkerRolePath -Bundle $bundle -Lane $lane)
    }

    $entry = Join-Path $BundleRoot 'start-wd-worker-lane.ps1'
    $terminal = [string](& $port.ResolveApplication 'wt.exe')
    $lines = New-Object 'System.Collections.Generic.List[string]'
    foreach ($lane in $bundle.lanes) {
        $agent = [string]$lane.agent
        $worktree = [string]$lane.worktree
        $byOperator = [string]$lane.start -ceq 'operator'
        try {
            if (-not $terminal) {
                throw 'Windows Terminal (wt.exe) was not found'
            }
            if (
                -not (Test-Path -LiteralPath $worktree -PathType Container) -or
                -not (Test-Path -LiteralPath (Join-Path $worktree '.git'))
            ) {
                throw "its worktree is missing: $worktree"
            }
            if (-not [string](& $port.ResolveApplication ([string]$lane.cli))) {
                throw ('{0} was not found' -f [string]$lane.cli)
            }
            if (& $port.TestLaneOpen $agent) {
                $lines.Add("Worker lane ${agent}: already open.")
                continue
            }
            if ($DryRun) {
                $lines.Add("Worker lane ${agent}: would open (dry run; nothing was started).")
                continue
            }
            $arguments = @(
                '-w', 'wd-worker-lanes',
                'new-tab',
                '--title', $agent,
                '--suppressApplicationTitle',
                '-d', $worktree,
                $HostPath
            )
            if ($byOperator) {
                $arguments += '-NoExit'
            }
            $arguments += @(
                '-NoProfile',
                '-ExecutionPolicy', 'Bypass',
                '-File', $entry,
                '-Agent', $agent,
                '-ExpectedManifestHash', [string]$bundle.manifest_hash
            )
            & $port.StartTab $terminal (Join-WdWorkerTerminalArguments -Arguments $arguments)
            # Only the request to Windows Terminal is known here. The window checks the package
            # itself and says in its own lines whether it is prepared or what it starts.
            if ($byOperator) {
                $lines.Add(
                    "Worker lane ${agent}: window requested; the lane is WAITING for you: when the window says it is prepared, type $([string]$lane.cli) in it."
                )
            }
            else {
                $lines.Add(
                    "Worker lane ${agent}: window requested; it checks the package and then starts $([string]$lane.cli) itself."
                )
            }
        }
        catch {
            $lines.Add("Worker lane ${agent}: NOT opened; $($_.Exception.Message).")
        }
    }
    return $lines.ToArray()
}

function Initialize-WdWorkerLaneBridge {
    # Binds this window to the lane's bridge identity from the pinned package: the same code
    # context and session starter as a fleet lane, with no wake watcher, no heartbeat job and
    # no liveness event. The launcher writes nothing on the bridge; the lane reports itself.
    param(
        [Parameter(Mandatory)] [object] $Bundle,
        [Parameter(Mandatory)] [object] $Lane,
        [Parameter(Mandatory)] [string] $RunId
    )

    $root = [string]$Bundle.root
    $deployment = $Bundle.deployment
    $agent = [string]$Lane.agent
    $prefix = 'tools-bootstrap/.agent-bridge/bin/'
    $pinned = @(
        $deployment.files.PSObject.Properties |
            Where-Object { ([string]$_.Name).StartsWith($prefix, [StringComparison]::Ordinal) }
    )
    foreach ($property in $pinned) {
        [void](Read-WdWorkerPinnedBytes `
                -BundleRoot $root -Deployment $deployment -RelativeName ([string]$property.Name))
    }
    # The session starter is run below and loads its helpers from its own folder. So the
    # package must pin the starter by name, and that folder may hold no file it does not pin.
    [void](Read-WdWorkerPinnedBytes `
            -BundleRoot $root -Deployment $deployment -RelativeName ($prefix + 'Start-AgentBridgeSession.ps1'))
    $bridgeBin = Join-Path (Join-Path (Join-Path $root 'tools-bootstrap') '.agent-bridge') 'bin'
    $pinnedNames = @($pinned | ForEach-Object { ([string]$_.Name).Substring($prefix.Length) })
    foreach ($file in @(Get-ChildItem -LiteralPath $bridgeBin -File -Force)) {
        if ($pinnedNames -cnotcontains [string]$file.Name) {
            throw 'worker lane bridge bootstrap folder does not match the installed package'
        }
    }
    $registry = ConvertFrom-WdWorkerJsonBytes -Bytes (
        Read-WdWorkerPinnedBytes -BundleRoot $root -Deployment $deployment `
            -RelativeName 'tools-bootstrap/configs/bridge_identity_registry.json'
    )
    $registered = $registry.identities.PSObject.Properties[$agent]
    if ($null -eq $registered -or [string]$registered.Value -cne [string]$Lane.agent_uuid) {
        throw "worker lane is not registered with this identity in the installed package: $agent"
    }
    foreach ($name in @('BridgeCodeContext.ps1', 'bridge-code-files.json', 'Invoke-WdBridgePython.ps1')) {
        [void](Read-WdWorkerPinnedBytes -BundleRoot $root -Deployment $deployment -RelativeName $name)
    }

    . (Join-Path $root 'BridgeCodeContext.ps1')
    [void](Initialize-WdBridgeCodeContext `
            -BundleRoot $root `
            -Deployment $deployment `
            -DefinitionPath (Join-Path $root 'bridge-code-files.json') `
            -PythonExecutable ([string]$Bundle.fleet.bridge_python.executable) `
            -Generation ([string]$deployment.source_commit).ToLowerInvariant() `
            -RuntimeRoot ([string]$Bundle.fleet.runtime_root))
    $env:WD_REBOOT_EXPECTED_MANIFEST_HASH = [string]$Bundle.manifest_hash

    $session = @{
        Agent                    = $agent
        RuntimeRoot              = [string]$Bundle.fleet.runtime_root
        RepoRoot                 = [string]$Lane.worktree
        RunId                    = $RunId
        Role                     = [string]$Lane.role
        AgentUuid                = [string]$Lane.agent_uuid
        Capabilities             = @($Lane.capabilities | ForEach-Object { [string]$_ })
        SkipBridgeRead           = $true
        SkipLiveness             = $true
        SkipWakeWatcher          = $true
        SkipHeartbeatJob         = $true
        RequireDedicatedWorktree = $true
        PrimaryRepoRoot          = [string]$Bundle.fleet.primary_repo_root
    }
    . (Join-Path $bridgeBin 'Start-AgentBridgeSession.ps1') @session | Out-Null
    if (@($Lane.capabilities) -ccontains 'mind_read') {
        $stage = 'helper_verification'
        try {
            $helper = Read-WdWorkerPinnedBytes -BundleRoot $root -Deployment $deployment -RelativeName 'Invoke-WdMindStartupRead.ps1'
            $stage = 'helper_load'
            . ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($helper).TrimStart([char]0xFEFF)))
            $stage = 'startup_read'
            $read = Invoke-WdMindStartupRead -BundleRoot $root -ExpectedManifestHash $Bundle.manifest_hash -Lane $agent -Worktree $Lane.worktree
            Write-Host ("Mind startup status for {0}: {1} ({2})" -f $agent, $read.outcome, $read.reason)
        } catch {
            Write-Host ("Mind startup status for {0}: refused ({1})" -f $agent, $stage) -ForegroundColor Yellow
        }
    }
}

function Start-WdWorkerLane {
    # Prepares this window for one worker lane and, for a launcher-started lane, runs its
    # program here. Throws before any change when the package or the lane does not verify.
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string] $BundleRoot,
        [AllowEmptyString()] [string] $ExpectedManifestHash = '',
        [Parameter(Mandatory)] [string] $Agent,
        [AllowEmptyString()] [string] $RunId = '',
        [switch] $PassThru,
        [hashtable] $Ports = @{}
    )

    $ErrorActionPreference = 'Stop'
    $port = Get-WdWorkerLanePorts -Override $Ports
    $bundle = Get-WdWorkerLaneBundle -BundleRoot $BundleRoot -ExpectedManifestHash $ExpectedManifestHash
    $match = @($bundle.lanes | Where-Object { [string]$_.agent -ceq $Agent })
    if ($match.Count -ne 1) {
        throw "'$Agent' is not a worker lane of this installed package"
    }
    $lane = $match[0]
    if (-not $bundle.enabled) {
        throw 'worker lanes are not enabled in this installed package'
    }
    $rolePath = Get-WdWorkerRolePath -Bundle $bundle -Lane $lane
    $bound = [string][Environment]::GetEnvironmentVariable('AGENT_BRIDGE_AGENT', 'Process')
    if ($bound -and $bound -cne $Agent) {
        throw "this window already belongs to lane '$bound'"
    }
    $byOperator = [string]$lane.start -ceq 'operator'
    $program = ''
    if (-not $byOperator) {
        $program = [string](& $port.ResolveApplication ([string]$lane.cli))
        if (-not $program) {
            throw ('{0} was not found' -f [string]$lane.cli)
        }
    }
    if (-not (& $port.HoldLane $Agent)) {
        throw "worker lane '$Agent' already has an open window"
    }
    if (-not $RunId) {
        $RunId = 'wd-worker-' + $Agent + '-' + [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
    }

    try {
        [void](& $port.InitializeBridge $bundle $lane $RunId)
    }
    catch {
        # A window that failed to bind must not keep the lane marked as open.
        $hold = Get-Variable -Name WdWorkerLaneHold -Scope Global -ValueOnly -ErrorAction SilentlyContinue
        if ($null -ne $hold) {
            $hold.Dispose()
            $global:WdWorkerLaneHold = $null
        }
        throw
    }

    $env:WD_AGENT_PROMPT_FILE = $rolePath
    # The lane's own name for git in this window. The address is in a reserved domain, so it
    # can never belong to a person or to an account on a hosting service.
    $env:GIT_AUTHOR_NAME = $Agent
    $env:GIT_COMMITTER_NAME = $Agent
    $env:GIT_AUTHOR_EMAIL = $Agent + '@waggledance.invalid'
    $env:GIT_COMMITTER_EMAIL = $Agent + '@waggledance.invalid'
    foreach ($variable in @($lane.environment.PSObject.Properties)) {
        [Environment]::SetEnvironmentVariable([string]$variable.Name, [string]$variable.Value, 'Process')
    }

    if ($byOperator) {
        Write-Host ("Worker lane {0}: this window is prepared." -f $Agent) -ForegroundColor Cyan
        Write-Host ("  Folder:    {0}" -f [string]$lane.worktree)
        Write-Host ("  Role file: {0}" -f $rolePath)
        # The first message has spaces; it is printed in single quotes, which it never contains.
        $line = (@([string]$lane.cli) + @($lane.arguments | ForEach-Object {
                    $text = [string]$_
                    if ($text.Contains(' ')) { "'" + $text + "'" } else { $text }
                })) -join ' '
        Write-Host ("{0} is NOT running yet. Type  {1}  and press Enter to start the lane." -f [string]$lane.cli, $line) `
            -ForegroundColor Yellow
        if ($PassThru) {
            return [pscustomobject]@{ agent = $Agent; state = 'waiting_for_operator'; role_file = $rolePath; run_id = $RunId }
        }
        return
    }

    Write-Host ("Worker lane {0}: starting {1}..." -f $Agent, [string]$lane.cli) -ForegroundColor Cyan
    # The program owns this window: its output is never captured here, or it would lose
    # the console. The caller therefore runs this function as a plain statement.
    & $port.InvokeProgram $program @($lane.arguments | ForEach-Object { [string]$_ })
    if ($PassThru) {
        return [pscustomobject]@{ agent = $Agent; state = 'ended'; role_file = $rolePath; run_id = $RunId }
    }
}
