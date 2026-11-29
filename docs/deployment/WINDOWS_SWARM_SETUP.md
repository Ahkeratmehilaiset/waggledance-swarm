# Prepare a portable WaggleDance swarm on Windows

Use this guide to prepare a local host layout and check it before staging a
bundle. The preflight uses the same layout resolver and template renderer as
the StageOnly path.

## Prepare the checkout and local settings

Open PowerShell 5.1 or later on Windows at the root of a primary Git checkout
on a fixed C: drive. The primary checkout needs a `.git` directory containing
`HEAD`. Use absolute, canonical C: paths for the layout. Keep directory roots
outside temporary directories and ZIP extraction paths, and use paths without
junctions or other reparse points. Spaces and Unicode characters are supported
in the layout.

Copy the [example host config](../../ops/windows/reboot/wd-host.example.json)
to the ignored `wd-host.json` at the checkout root. If you already have that
file, keep it and edit the existing paths.

```powershell
$wdCheckout = (Get-Location).Path
$wdHostExamplePath = Join-Path $wdCheckout 'ops\windows\reboot\wd-host.example.json'
$wdHostConfigPath = Join-Path $wdCheckout 'wd-host.json'
[IO.File]::Copy($wdHostExamplePath, $wdHostConfigPath, $false)
```

Set all nine path fields in the example for your machine. Keep the schema
`wd.host-paths.v1`. The renderer derives the recovery-state directory from the
parent of `handshake_root`, so choose that parent as part of the layout.

| Field | Point it to |
| --- | --- |
| `machine_root` | The directory where this machine's swarm files belong |
| `primary_repo_root` | The primary Git checkout |
| `bridge_runtime_root`, `bundle_store`, `handshake_root`, `lane_worktrees_root` | The planned directories for the bridge, bundles, handshakes and lane worktrees |
| `git_executable`, `bridge_python_executable` | The local Git and Python `.exe` files |
| `codex_config_path` | The local Codex configuration file |

## Run the read-only preflight

From the same checkout, run [Test-WdHostSetup.ps1](../../ops/windows/reboot/Test-WdHostSetup.ps1)
with the explicit layout path.

```powershell
$wdHostConfigPath = Join-Path (Get-Location).Path 'wd-host.json'
& .\ops\windows\reboot\Test-WdHostSetup.ps1 -HostConfigPath $wdHostConfigPath -DryRun
```

The JSON report includes the host configuration's SHA-256 and one check for each
required input or planned directory. The preflight looks for the Git `.git\HEAD`
file, the configured Git and Python executable files, and the Codex
configuration file. A missing required file is reported as `missing` with a
nonzero exit code. A valid layout with all required files present reports
`ok`. Future output directories may be listed as `planned`.

The `templates` entries compare SHA-256 values for the source and in-memory
rendering of `wd-fleet.json` and `wd_supervisor_loop.json`. The command leaves
files and directories untouched.

This report covers the layout and local staging inputs. Bundle staging verifies
the source and executable pins separately. The portable launchers, scheduler
wiring and activation have their own review and approval steps.
