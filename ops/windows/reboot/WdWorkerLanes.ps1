<#
.SYNOPSIS
    Optional worker lanes of the fleet: Grok Build and Antigravity in their own windows.

.DESCRIPTION
    Dot-source only. A worker lane has a bridge identity, its own worktree and an installed
    role file. It has no vote, no review slot, no merge, no wake watcher and no Mind read, and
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
        # The pinned Antigravity project of an operator lane: its rules file and the program,
        # both relative to the user's profile folder. Only the agy operator lane may carry one.
        $pinProperty = $lane.PSObject.Properties['agy_pin']
        $pinnedProject = ''
        if ($null -ne $pinProperty) {
            $pin = $pinProperty.Value
            $pinNames = @($pin.PSObject.Properties | ForEach-Object { [string]$_.Name } | Sort-Object)
            $pinMatch = [regex]::Match([string]$pin.project_file,
                '^\.gemini/config/projects/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.json$')
            if (
                [string]$lane.start -cne 'operator' -or [string]$lane.cli -cne 'agy' -or
                ($pinNames -join ',') -cne 'program_file,program_sha256,program_version,project_file,project_sha256' -or
                -not $pinMatch.Success -or
                [string]$pin.project_sha256 -cnotmatch '^[0-9A-F]{64}$' -or
                [string]$pin.program_file -cne 'AppData/Local/agy/bin/agy.exe' -or
                [string]$pin.program_sha256 -cnotmatch '^[0-9A-F]{64}$' -or
                [string]$pin.program_version -cnotmatch '^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}$'
            ) {
                throw "worker lane configuration has a malformed agy pin for $agent"
            }
            $pinnedProject = $pinMatch.Groups[1].Value
        }
        # An operator-started lane's arguments are only printed for him to type; no fleet code
        # runs them. They must still be plain options, so the printed line is the whole line.
        # The one value allowed is the pinned project, right after --project.
        if ([string]$lane.start -ceq 'operator') {
            $printed = @($lane.arguments | ForEach-Object { [string]$_ })
            for ($index = 0; $index -lt $printed.Count; $index++) {
                if (
                    $printed[$index] -ceq '--project' -and $pinnedProject -and
                    ($index + 1) -lt $printed.Count -and $printed[$index + 1] -ceq $pinnedProject
                ) {
                    $index++
                    continue
                }
                if (
                    $printed[$index] -ceq '--prompt-interactive' -and ($index + 1) -lt $printed.Count -and
                    $printed[$index + 1] -ceq (Get-WdWorkerOperatorFirstPrompt)
                ) {
                    $index++
                    continue
                }
                if (
                    $printed[$index] -cnotmatch '^--[a-z][a-z0-9-]{1,63}$' -or
                    @('--project', '--prompt-interactive') -ccontains $printed[$index]
                ) {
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
    # The one first message an operator-started lane may be given on its printed line: the
    # same words as the last argument of the Grok lane's launch line.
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
        UserProfile        = { return [Environment]::GetFolderPath('UserProfile') }
        # A file's SHA-256 in upper-case hex, or '' when there is no such file. The file is only
        # read; a program is never run to be hashed.
        HashFile           = {
            param([string] $Path)
            if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return '' }
            $stream = [IO.File]::OpenRead($Path)
            try {
                $sha = [Security.Cryptography.SHA256]::Create()
                try { return ([BitConverter]::ToString($sha.ComputeHash($stream)) -replace '-', '') }
                finally { $sha.Dispose() }
            }
            finally { $stream.Dispose() }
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
    $agyChanged = $null
    $agyPin = $lane.PSObject.Properties['agy_pin']
    if ($null -ne $agyPin) {
        # The lane's deny rules live in this one pinned file. A missing or changed file means
        # the window is not prepared. No fleet code ever writes it.
        $profileRoot = [string](& $port.UserProfile)
        $projectPath = Join-Path $profileRoot ([string]$agyPin.Value.project_file).Replace('/', '\')
        if ([string](& $port.HashFile $projectPath) -cne [string]$agyPin.Value.project_sha256) {
            throw ("worker lane '{0}' is NOT prepared: its Antigravity project file {1} is missing or " +
                "changed (pinned sha256 {2}). After a clean probe of every rule, re-pin it by a pull request.") -f
                $Agent, $projectPath, [string]$agyPin.Value.project_sha256
        }
        # The printed line starts exactly this file, so the file checked is the file that runs.
        # agy updates itself. A changed program does not stop the lane: it makes the full probe
        # set the lane's first step. A missing program means the window is not prepared. The
        # program file is hashed, never run.
        $programPath = Join-Path $profileRoot ([string]$agyPin.Value.program_file).Replace('/', '\')
        $programHash = [string](& $port.HashFile $programPath)
        if (-not $programHash) {
            throw ("worker lane '{0}' is NOT prepared: its agy program {1} is missing.") -f $Agent, $programPath
        }
        $agyChanged = $programHash -cne [string]$agyPin.Value.program_sha256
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
    if ($null -ne $agyChanged) {
        # The role file reads this: 'yes' makes the full probe set the lane's first step.
        $env:WD_AGY_CHANGED = $(if ($agyChanged) { 'yes' } else { 'no' })
        # The exact program file the printed line starts, and its pinned hash: the lane hashes
        # that same file itself, at its start and at each of its own checks, so an update
        # between this preparation and the start, or while it runs, is never missed.
        $env:WD_AGY_PROGRAM = $programPath
        $env:WD_AGY_PINNED_SHA256 = [string]$agyPin.Value.program_sha256
    }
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
        if ($agyChanged) {
            Write-Host (("agy has changed since its pin (pinned version {0}): the lane's first step is the full " +
                "probe set of its role file, before any work.") -f [string]$lane.agy_pin.program_version) `
                -ForegroundColor Yellow
        }
        $shown = [string]$lane.cli
        if ($null -ne $agyPin) {
            # The verified file itself, never a name that the shell looks up, as a literal string
            # so that nothing in the path is expanded.
            $shown = "& '" + $programPath.Replace("'", "''") + "'"
        }
        # The first message has spaces; it is printed in single quotes, which it never contains.
        $line = (@($shown) + @($lane.arguments | ForEach-Object {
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
