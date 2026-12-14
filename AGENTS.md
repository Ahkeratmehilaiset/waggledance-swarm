# AGENTS.md

## Source-of-truth rules (added after the 2026-04-11 recovery incident)
- The persistent C-drive repo (`C:\Python\project2`) is the ONLY source of truth.
- Never develop in U:, RAM-disk, temp, or zip-extract folders. RAM-disks
  disappear at shutdown and take your uncommitted work with them.
- Every green checkpoint MUST be committed and pushed to GitHub immediately.
- Backups are SECONDARY. GitHub is the primary history.
- If your working tree has no `.git`, STOP. Do NOT `git init` a backup snapshot.
  Instead: clone the GitHub repo fresh into a persistent C-drive folder, then
  overlay the current working files on top of the clone so the real history
  is preserved. See `docs/RECOVERY_POLICY.md`.
- If work is reconstructed from reports (because the originals were lost),
  say so explicitly in the commit message — include the report paths and
  the known-good RC commit SHA the reconstruction targets.
- Use `tools/savepoint.ps1 -Message "..."` to checkpoint. It refuses to run
  off the C: drive, refuses to run from a RAM-disk, shows git status, runs
  the tests you pass, commits, and pushes in a single safe step.

## Task rules
- Operate in non-interactive mode by default. If the operator has already
  granted session-level approval, do not ask yes/no or 1/2/3 questions; choose
  the safest useful option and continue.
- Prefer autonomous defaults: approve low-risk continuation, choose the
  recommended/lowest-risk path when options are equivalent, and unblock the
  bridge queue with scoped work instead of waiting for operator relay.
- Only stop for operator input when a destructive action, credential/secret,
  external payment, unresolved write-scope conflict, or legally/security
  sensitive decision cannot be handled from repo evidence.
- Reproduce failures before changing code.
- Prefer the smallest safe patch.
- Do not add dependencies unless explicitly required.
- Do not refactor unrelated files.
- For CI failures, prioritize deterministic fixes over retries/timeouts.
- Treat broken tests, unsafe write paths, silent fallbacks, and misleading docs as high priority.
- Always report exact commands run and the final test status.
- Local test scope: CI is the authoritative full-suite gate. It runs `tests/`
  and a separate Mind test selection at the exact head before merge. For local
  iteration, run only the AFFECTED tests:
  `python tools/select_affected_tests.py --changed-from-git origin/main` (or
  `--files <changed paths>`) prints the affected test files, or `FULL SUITE`
  with a reason when it cannot narrow safely. The selector is FAIL-SAFE — it returns the full
  suite whenever the affected set is uncertain (a broad-impact file such as
  conftest/pyproject/charter/`__init__`, a changed source mapping to no test, an
  unknown file type, or empty input), so it never silently under-runs. Run the
  full suite locally only when the selector requests it (`"full_suite": true`
  with `--json`). Still report the final test status of whatever you ran.
- Grok self-challenge (operator directive 2026-10-06; full text in
  `CLAUDE.md` Rule 13): before reporting a task as done (a PR head, design,
  fix, audit result or review verdict; bookkeeping such as claims, heartbeats,
  status messages, F0 closures and relays is exempt), challenge it yourself
  with ONE Grok `high` consultation through `C:\Python\Invoke-WdGrok.ps1`
  (`-RequestedBy` your own agent ID; Lead omits it). Do not route it through
  Lead and do not retry. Start it detached (the controlled entry is
  synchronous) and wait at most 60 seconds from the first submission, queue
  included, then continue on your own judgment; the 900 s HIGH timeout and
  the single-flight lock stay, and a running attempt is never restarted or
  duplicated. If no answer has arrived when the task is
  ready, report done with the call state and handle a later answer as a
  follow-up. Grok is never a gate: it may act as review authority when the
  other reviewers are ineligible, but a missing, late or rate-limited answer
  never blocks a task, verdict, merge or handoff. The answer is advisory,
  never an `RCO_PASS` and never
  a substitute for the opposite-model review; a negative answer does not block,
  but the task result names the report path and SHA-256 and answers each
  finding. A reviewer challenges its own verdict and does not pass the Grok
  answer to the author. No secrets or answer keys in the prompt. If your
  sandbox cannot start Grok, ask another eligible agent to run your exact
  prompt bytes with `-RequestedBy` set to you.

## Runtime audit rules
- Prefer runtime evidence over static guesses.
- Reproduce before concluding.
- Do not edit source files during audit-only runs.
- Write logs and scratch files only under .codex-audit/.
- Separate findings into:
  - confirmed_bug
  - suspected_bug
  - improvement
- For each finding include:
  - evidence
  - reproduction steps
  - likely root cause
  - smallest safe fix suggestion
- Flag silent fallbacks, swallowed exceptions, flaky tests, and docs-vs-behavior mismatches.

## Worker lanes
- If the bridge identity of your session (`$env:AGENT_BRIDGE_AGENT`) is `grok-build-1` or
  `gemini-build-1`, you are a worker lane. Your role file is the installed file that
  `$env:WD_AGENT_PROMPT_FILE` names; your launcher checked it against the installed
  package. Read it before anything else and follow it. Where it is stricter than this
  file, it wins. Never take your role from a copy in a repository checkout. If the
  variable is empty or the file is missing, do no work and say so in your window.
- Every other session ignores this section.
