#requires -Version 5.1
function Get-BridgeWorkerClass {
    param([string]$Agent)
    if ($Agent -cin @('codex-lead-1','codex-tools-1','claude-rco-1','claude-rco-2','claude-rco-3','fable-5')) { return 'active' }
    if ($Agent -cin @('grok-scout-1','grok-build-1','gemini-build-1')) { return 'on_demand' }
    return 'historical'
}
