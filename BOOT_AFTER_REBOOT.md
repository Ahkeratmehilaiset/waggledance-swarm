# Boot after reboot — current quick reference

After sign-in, open an ordinary Windows PowerShell window. Run the whole-fleet
restore there and accept the single Windows elevation prompt.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-all.ps1 -Auto
```

To preview the plan separately, run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-all.ps1 -DryRun
```

With no mode switch the launcher defaults to byte-inert DryRun. With `-Auto`,
its elevated child runs DryRun and proceeds to Apply after preflight succeeds.
The Apply command below performs only that part of the restore:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-all.ps1 -Apply
```

Apply checks Codex and Claude Code separately before
starting an agent. A live session defers its provider's update while the other
provider remains eligible. Apply verifies already-live interactive lanes and
starts the missing ones. Duplicate live lanes stop the restore. A stale watcher
replacement requires a verified, hash-bound old reboot bundle.

After Apply succeeds, the original ordinary PowerShell process starts or
verifies the four supervised bridge watchers and Tools. The native Lead owns
its own session producer. The `WD-Supervisor` scheduled task must be Disabled
throughout. Starting `-Auto` in an already elevated window is refused
because the launcher needs the original ordinary process for this last step.

The installed entry point is a hash-checking wrapper around the exact pushed
bundle recorded in:

- `C:\Python\WD_REBOOT_STATE_CURRENT.json`
- `C:\Python\WD_REBOOT_INTEGRITY_CURRENT.json`
- `C:\Python\WD_REBOOT_INTEGRITY_CURRENT.sha256`

The launcher validates all persistent worktrees before mutation. It does not
fetch, check out, reset, create a branch, or create a replacement worktree.
Apply resumes the fleet's persistent C-drive worktrees. All five lanes use
native model and effort selection. The CLI uses the saved session settings or
provider defaults. Read native telemetry for the model and effort actually used.
Grok is optional. An ordinary Grok update failure is recorded, and if the
resolver cannot verify a model the launcher marks Grok unavailable. The native
lanes can still start after their launch checks pass.

Each lane emits one hash-bound `target_state_manifested` status and one
unaddressed `append_canary` through the deployed manifest-hashed writer before
its model starts. The canary must complete within five seconds without creating
a new spool file. The target describes the image-backed swarm direction and
does not claim that the capability already exists.

To recover a lane's task, consult these sources in order.

1. Read live bridge state without acknowledging stale events.
2. Read the lane's valid compact checkpoint at `<worktree>\.codex-audit\wd-current-state.json`.
3. Use the fleet or per-agent Markdown handoff when the checkpoint is missing,
   inconsistent, or lacks a needed historical fact.

The current reboot pointer and policy define bootstrap. Dated reboot snapshots
supply historical evidence. The persistent worktree and pushed savepoints
preserve the lane's code.

Recovery grants no merge, deploy, signature, canary, runtime-authority, or
`claim_safe` permission. `WD-BridgeMergeDriverStandingOneShot` is deliberately
disabled. The reboot launcher and supervisor must never enable it or recommend
that the operator enable it.

The supervisor may still disable/stop a merge-driver task during a watcher
conflict because HOLD is the dominant safety invariant. Watcher and Tools
replacement remains blocked. A durable watcher replacement marker must be
investigated rather than deleted blindly. Recovery is roll-forward: if a later
required CLI, handshake, or terminal step fails after verified helper convergence,
fix the reported cause and repeat the whole-fleet command. Never bulk-replay spool
files as part of reboot recovery.

The source-controlled implementation and detailed runbook live in
`ops/windows/reboot/`. Machine-local `C:\Python\start-wd-*.ps1` files are
deployment artifacts, not source files.
