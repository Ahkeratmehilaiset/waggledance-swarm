# Verify Bridge Consensus Conformance

**Status:** active conformance contract for the bridge-consensus verifier.
**Scope:** `tools/idle_consensus_auto_merge.py::verify_bridge_consensus`,
`tests/tools/test_verify_bridge_consensus_conformance.py`, and
`tests/tools/verify_bridge_consensus_conformance_corpus.json`.
**Companion:** `docs/architecture/BRIDGE_CONSENSUS_APPROVAL_V1.md`.

## Purpose

`verify_bridge_consensus` is the fail-closed verifier for autonomous merge
approval. It accepts only a head-bound bridge consensus:

1. For non-build-authored PRs, `codex-lead-1` posts a non-author
   build-consensus approval at the exact PR head.
2. For non-build-authored PRs, `codex-tools-1` posts a non-author
   build-consensus approval at the exact PR head.
3. One eligible non-author from `DEFAULT_RCO_AGENTS` posts an `rco_pass` at
   the exact PR head. The roster includes `claude-rco-1`, `claude-rco-2`, and
   `claude-rco-3`. The verifier counts an RCO3 pass only with matching enrollment
   evidence. This is the ordinary single-slot route. See the [roster definition](../../tools/check_rco_pass_present.py)
   and [roster amendment](BRIDGE_CONSENSUS_APPROVAL_V1.md).

For lead-authored or tools-authored PRs, the author's own build slot is recorded
as a waiver rather than an approval. The other build peer remains mandatory and
head-bound, a recognized non-author RCO pass remains mandatory, and a later
block from the build author makes the waiver unsatisfied until cleared.

Silence, stale approvals, duplicate identities, wrong identities, missing
head binding, RCO author self-review, missing peer approval under a build-author
waiver, out-of-set statuses, or a later veto from any recognized RCO must
refuse. A waived build-author slot plus only an RCO is never enough.

## Locked Corpus

`tests/tools/verify_bridge_consensus_conformance_corpus.json` is the versioned
offline corpus for this contract. It uses synthetic bridge events only: no
network, no wallclock dependency, no real credentials, and no live bridge
state. The paired test drives the real verifier directly over every corpus
case.

The corpus intentionally locks:

- missing lead, tools, or RCO identity;
- duplicate or self-approving identity sets;
- approvals at a different or stale head;
- lead/tools approvals that are not head-bound;
- a wrong agent attempting to satisfy a required role;
- RCO author self-review attempts;
- lead/tools author-slot waiver with the other build peer missing;
- valid lead/tools author-slot waiver with the other build peer and RCO present;
- later veto events from either of the two RCOs represented in the corpus;
- build statuses outside `BUILD_CONSENSUS_STATUSES`;
- valid allow cases with three distinct, head-bound identities for non-build
  authors.

The test also asserts the required refuse and allow case-name sets exactly.
Deleting a required case or weakening the wrong-agent guard must fail the
suite.

## Change Procedure

Any intentional semantic change to `verify_bridge_consensus` must update this
document, the corpus, and the conformance test in the same PR. The update must
explain which fail-closed behavior changed and add or revise cases so the
new contract remains deterministic and explicit.

This document is descriptive; the enforcement lives in the verifier and the
locked conformance tests.
