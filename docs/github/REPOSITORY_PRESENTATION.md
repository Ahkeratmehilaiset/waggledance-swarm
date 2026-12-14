# Repository Presentation Surface - WaggleDance

This file tracks the repository's external-facing GitHub presentation:
the GitHub "About" text, topic tags, README positioning, and the short
truth boundary for release readers.

This document is descriptive. Applying GitHub repository metadata is an
operator action. This PR does not run `gh repo edit` and does not change
the currently applied GitHub About text.

## Current GitHub About Text

Leave the currently applied repository description unchanged unless the
operator explicitly asks for a metadata update. Live About text, read
with `gh repo view` on 2026-11-28 (it matched the `README.md` tagline before PR 2211):

> Local-first AI runtime: solver-first routing over two hex topologies with MAGMA-audited provenance; a multi-agent coding bridge whose merge gate binds approvals to the exact commit; and Mind, a local read-only index of the bridge work log. Offline profile S, opt-in cloud profile L.

Earlier About text (R22/R23 era), kept as the record:

> Local-first AI runtime that routes 10k+ solver descriptors at warm p99 0.05 ms (1000/1000 hits, zero fallback) and spawns 1004 live agent clones in 120 s. Hex-mesh routing, MAGMA-audited provenance, agent-bridge autonomy fabric. Profile S (fully offline) or Profile L (opt-in cloud). BUSL.

The earlier wording was retained per operator instruction until the
About text was changed; this file only mirrors the live text.

## Suggested Topics / Tags

Current GitHub topics (14, read with `gh repo view` on 2026-11-28):

* `multi-agent`
* `ollama`
* `ai-runtime`
* `local-first`
* `solver-first`
* `mqtt`
* `prometheus`
* `pytorch`
* `sklearn`
* `agent-bridge`
* `hexagonal-topology`
* `local-memory`
* `retrieval`
* `windows`

The earlier R22/R23 topic set also carried `iot`, `autonomous-learning`,
`chromadb`, `finnish-nlp`, `opentelemetry`, `smart-home`, `busl-license`,
`autogrowth` and `autonomy-fabric`; those are no longer applied.

Avoid topic or About wording that implies AGI, consciousness, raw model
superiority, or cross-vendor ranking.

## One-Paragraph External Summary

WaggleDance is a local-first Python runtime for routing structured work
through deterministic solvers before learned fallback. It ships a bounded
six-family auto-growth lane, capability-aware routing through a SQLite
control plane, MAGMA audit/provenance surfaces, and a multi-agent coding
bridge: a swarm of Codex and Claude lanes, plus an advisory Grok helper,
coordinates through one append-only event log, and the merge gate binds
approvals to the exact commit. Mind is a local, read-only index of the
bridge work log. Profile S stays fully offline;
Profile L can opt into cloud LLM calls with PII redaction and fail-closed
provider behavior.

## What Is Real Now

* Solver-first routing and six-family deterministic solver execution.
* Runtime-gap mining and replay into allowlisted low-risk solver specs.
* Capability-aware dispatch with synthetic 10k and 50k descriptor scale
  measurements.
* MAGMA event/provenance/trust adapters and replay surfaces.
* Multi-agent coding bridge: Codex and Claude lanes, plus an advisory
  Grok helper, coordinate through one append-only event log, and pull
  request approvals bind to the exact commit. Its substrate dates from
  R22/R23:
  * wake-on-event coordination,
  * heartbeat for long tasks,
  * stale-claim release,
  * per-agent worktree bootstrap,
  * process-isolated role review helpers.
* Profile S offline mode and Profile L opt-in cloud path with redaction.
* Group-call language pipeline for packing multiple specialist agent
  slots into one structured English LLM call while keeping Finnish as an
  edge-language option.

## Measured Claims (dated 2026-05-10)

These are the local claim-audit numbers of 2026-05-10 (dated; not rerun).
For the numbers measured on 2026-11-27 at commit `95643d57` (the v3.14.0 runtime; warm p99 0.020 ms
at 10k descriptors, 1745 agent objects spawned in 120 s) see the
`README.md` section "Measured (dated)" and
`docs/benchmarks/release-claim-evidence.md`:

* 10,000 synthetic solver descriptors: 1,000/1,000 capability hits,
  zero FIFO fallback, zero miss, warm p99 0.0497 ms.
* 50,000 synthetic solver descriptors: 2,000/2,000 capability hits,
  zero FIFO fallback, zero miss, warm p99 0.2198 ms.
* Mined solver dispatch: 30 runtime signals -> 14 candidates -> 6
  allowlisted registered solvers; 18/18 dispatch cases passed across
  the six low-risk families.
* 2D branch isolation is measured, not solved: single-hot cross-branch
  load caused 2.806x p99 degradation; adversarial cold-flood load caused
  12.217x p99 degradation in the latest local audit.
* Live agent object/runtime capacity audit: 81 templates and 1004 live
  agent clones in 120 s. This is not a claim of 1004 simultaneous live
  LLM calls.

## What Is Alpha / Pending

* v3.11.0-r20-axis-b-activated-alpha is a prerelease. It is not promoted
  to v3.11.0 stable.
* v3.12.0 stable was never published. GitHub releases v3.13.0
  (2026-11-26) and v3.14.0 (2026-11-28, Latest) were cut separately;
  the v3.12.0 release gate in `docs/release/RELEASE_READINESS.md` is
  unchanged.
* Profile L cloud LLM use is opt-in and must pass the redaction and
  budget gates.
* 2D topology is the current release shape. R25 3D / per-cell sharding
  remains a scout/measurement topic and is not part of the current
  release surface.
* Docker is supported as a reproducibility/runtime vehicle, but the
  stable image/tag policy remains tied to v3.8.0 until R22.5 promotion.

## What Is Not Claimed

* No consciousness, sentience, AGI, or human-like understanding claim.
* No raw-intelligence superiority claim.
* No "world's fastest" or cross-vendor ranking claim.
* No claim that 50k cold lookup is low-latency; the measured 50k cold
  p99 was 354.8117 ms.
* No claim that branch isolation is solved; it is the next measured
  scaling bottleneck.
* No claim that the live-agent clone measurement equals 1004 concurrent
  LLM completions.

## README / Release Mapping

* `README.md` is the GitHub landing page and carries the v3.14.0
  public positioning (Bridge and Mind, measured numbers dated).
* `CHANGELOG.md` is the chronological release and sprint ledger.
* `docs/release/RELEASE_READINESS.md` is the release-state and gate
  summary.
* `docs/deployment/DOCKER_QUICKSTART.md` is the Docker reproduction and
  deployment-status guide.
* `iterations/codex_scout_tasks/r22_2d_branch_isolation_baseline_2026_05_10.md`
  records the R22 branch-isolation measurement.
* The local 10k/50k solver and group-call claim audit of 2026-05-10 is
  repeated in this document because `.codex-audit/` is scratch state,
  not a public release artifact. The measurement of 2026-11-27 at commit
  `95643d57` is in the `README.md` section "Measured (dated)" and in
  `docs/benchmarks/release-claim-evidence.md`.

## Apply Metadata

Only the operator should update GitHub repository metadata. Suggested
commands, if explicitly requested later:

```powershell
gh repo edit Ahkeratmehilaiset/waggledance-swarm `
  --description "<operator-approved text>"
```

Do not apply social preview or topic edits from an autonomous docs PR
unless the operator asks for that exact action.
