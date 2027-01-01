# Idle Autonomy Charter v1

**Status:** operator-authorized 2026-05-18
**Authorization source:** operator memory `feedback_codex_pre_approves_all_changes_2026-05-13` extended to idle-window operation per operator directives 2026-05-18 (see Operator Quotes below).
**Companion docs:** `docs/architecture/IDLE_PROTOCOL_V1.md`, `docs/architecture/IDLE_CONSENSUS_ARTIFACT_V1.md`, `docs/architecture/MAGMA_SUBSTRATE_AUDIT_2026_05_17.md`, `docs/architecture/POLICY_SURFACE_V0.md`.

## Purpose

This charter defines the conditions under which an idle-protocol soft or hard consensus event may be **automatically promoted to a merged pull request** without operator presence in the loop.

`tools/idle_consensus_to_pr.py` evaluates the consensus and candidate diff against the charter and reports eligibility for the draft-PR step. At merge time, `tools/idle_consensus_auto_merge.py` checks the PR status and merge gates. It reports the proposed command by default and invokes it only with `--apply` after the gates pass. The charter defines:

1. The **allowlist** of file paths an autonomous merge may modify.
2. The **denylist** of file paths an autonomous merge must refuse (DRAFT PR remains for operator review).
3. The **code pattern denylist** of substantive code changes an autonomous merge must refuse regardless of path.
4. The **parallel conditions** that must all hold for an autonomous merge.
5. The **escalation categories** that always require operator handling.

The charter is **operator-authorized** but **not operator-implemented**. Agents read and enforce it.

## Operator Quotes (verbatim, Finnish)

These are the operator-directive statements that motivated this charter. They are reproduced verbatim for substrate transparency.

* 2026-05-18 05:46Z: "halua tästä täysin automaattisen"
* 2026-05-18 05:53Z: "konsensus on maailman tehokkaimmilla agenteilla ei minulla"
* 2026-05-18 05:53Z: "muuten työ keskeytyy ja taas odotellaan"
* 2026-05-18 05:43Z: "Bridgen yksi tarkoitus on SELF envolving ja developmet perustuen analyyseihin ja faktoihin"
* 2026-05-18 05:55Z: "tavoite on mahdollisimman tehokas agenttien välinen toiminta ja autonominen"
* 2026-05-18 06:48Z: "TEHKÄÄ IDLE JA BRIDGE VALMIIKSI"
* 2026-05-29: "rakenna kuvan mukainen järjestelmä ei pelkkää substraattia, kaikki ilman operaattori kyselyitä, kyselyt hoidetaan bridgen consensuksella" (build the storyboard system, not just substrate; all without per-action operator queries; approvals via bridge consensus — see `BRIDGE_CONSENSUS_APPROVAL_V1.md`)

## Allowlist

An autonomous merge is permitted to modify files **only** within these paths. Every changed path in the PR diff must match one of these entries.

* `tools/**` (except code-pattern denylist below)
* `tests/**`
* `schemas/v3_13_0/**` (except gate fields — see code pattern denylist)
* `docs/architecture/**` (except denylist below)
* `docs/benchmarks/**`
* `docs/operations/**`
* `docs/security/**`
* `waggledance/core/magma/**`
* `waggledance/core/idle_protocol*`
* `waggledance/core/pdam_close_solver.py`
* `waggledance/core/idle_consensus*`
* Pattern `*_helper.py` (cross-module helper extractions)
* Pattern `shared_*.py` (shared substrate code)

## Denylist (file paths)

The loader also rejects package directories and compiled replacements for protected Python modules, and compiled bytecode. For importable files (.py, .pyc, .pyd or .so) under tools or tests, the loader checks every directory and file name before the first dot, ignoring case. Names from the running interpreter's standard library, jsonschema, yaml, pydantic or pytest require operator review. Under tests, the same restriction covers waggledance at any depth, a top-level tools module and nested tools names below the first directory. Ordinary files under tests/tools remain eligible. All conftest.py files and pytest configuration files under tests require operator review. Static import checks do not cover dynamically constructed imports, arbitrary data dependencies or PowerShell callers. These rules and the Rule 12 budget take effect in the installed gate only after operator deployment.

An autonomous merge **must refuse** to modify files matching any denylist entry. The DRAFT PR remains and the `operator-review-required` label is applied. Operator must merge manually.

* `CLAUDE.md` (operator rules)
* `memory/**` (Claude auto-memory + operator-extended)
* `.agent-bridge/bin/**` (bridge gate scripts themselves)
* `configs/bridge_event_validation_waivers.json` (waiver state)
* `docs/architecture/STAGE2_CUTOVER_RFC.md`
* `waggledance/core/magma/__init__.py` (gate input or regression test)
* `waggledance/core/magma/confidence_decay.py` (gate input or regression test)
* `schemas/v3_13_0/evaluation_result.v0.json` (gate input or regression test)
* `schemas/v3_13_0/evaluation_result.v1.json` (gate input or regression test)
* `schemas/v3_13_0/magma_receipt.v1.json` (gate input or regression test)
* `tools/migrate_to_vector_root.py` (gate input or regression test)
* `tests/phase10/test_truth_regression.py` (gate input or regression test)
* `tests/__init__.py` (gate regression or test support)
* `tests/phase10/__init__.py` (gate regression or test support)
* `tests/phase10/conftest.py` (gate regression or test support)
* `tests/security/__init__.py` (gate regression or test support)
* `tests/security/conftest.py` (gate regression or test support)
* `tests/security/p4c_corpus/__init__.py` (gate regression or test support)
* `tests/security/p4c_corpus/conftest.py` (gate regression or test support)
* `tests/tools/__init__.py` (gate regression or test support)
* `tests/tools/conftest.py` (gate regression or test support)
* `tests/tools/test_bridge_chain_source.py` (gate regression or test support)
* `tests/tools/test_bridge_code_package_closure.py` (gate regression or test support)
* `tests/tools/test_bridge_diff_privacy.py` (gate regression or test support)
* `tests/tools/test_bridge_event_taxonomy.py` (gate regression or test support)
* `tests/tools/test_bridge_named_mutex.py` (gate regression or test support)
* `tests/tools/test_bridge_next_action.py` (gate regression or test support)
* `tests/tools/test_bridge_rco_enrollment.py` (gate regression or test support)
* `tests/tools/test_bridge_segment_chain.py` (gate regression or test support)
* `tests/tools/test_check_bridge_changes_requested.py` (gate regression or test support)
* `tests/tools/test_check_rco_pass_present.py` (gate regression or test support)
* `tests/tools/test_idle_check.py` (gate regression or test support)
* `tests/tools/test_idle_consensus_artifact.py` (gate regression or test support)
* `tests/tools/test_idle_consensus_to_pr.py` (gate regression or test support)
* `tests/tools/test_operator_path_exception.py` (gate regression or test support)
* `tests/tools/test_pr_status_snapshot.py` (gate regression or test support)
* `tests/tools/test_rule12_grok_gate_wiring.py` (gate regression or test support)
* `tests/tools/test_rule12_grok_ledger_adapter.py` (gate regression or test support)
* `tests/tools/test_rule12_pool_rco_fallback.py` (gate regression or test support)
* `tests/tools/test_wd_grok_helper.py` (gate regression or test support)
* `tests/unit/__init__.py` (gate regression or test support)
* `tests/unit/conftest.py` (gate regression or test support)
* `tests/contracts/test_bridge_peer_block_status_contract.py` (gate evidence)
* `tests/tools/test_bridge_chain_gate_pin.py` (gate evidence)
* `tests/tools/test_bridge_chain_requests.py` (gate evidence)
* `tests/tools/test_bridge_closeout_gate_invariants.py` (gate evidence)
* `tests/tools/test_bridge_consensus_approver.py` (gate evidence)
* `tests/tools/test_bridge_drain_replay_backoff.py` (gate evidence)
* `tests/tools/test_bridge_gate_history.py` (gate evidence)
* `tests/tools/test_bridge_identity_registry_reverse_binding.py` (gate evidence)
* `tests/tools/test_bridge_loop_tick.py` (gate evidence)
* `tests/tools/test_bridge_ordered_refusal.py` (gate evidence)
* `tests/tools/test_bridge_queue_chain_proof.py` (gate evidence)
* `tests/tools/test_wd_mind_cache_builder_integration.py` (gate test dependency)
* `tests/tools/test_wd_mind_content_query_readonly.py` (gate test dependency)
* `tests/tools/test_wd_reboot_bundle.py` (gate test dependency)
* `tests/tools/wd_mind_owned_compat.py` (gate test dependency)
* `tests/tools/test_bridge_reply_chain.py` (gate evidence)
* `tests/tools/test_bridge_sequence_integration.py` (gate evidence)
* `tests/tools/test_bridge_strict_history.py` (gate evidence)
* `tests/tools/test_bridge_v2_contract_kernel.py` (gate evidence)
* `tests/tools/test_bridge_write_agent_event.py` (gate evidence)
* `tests/tools/test_build_bridge_message_template.py` (gate evidence)
* `tests/tools/test_build_promotion_snapshot.py` (gate evidence)
* `tests/tools/test_cause_b_rco_finding_blocks_by_type.py` (gate evidence)
* `tests/tools/test_check_proven_safe_autosign_class.py` (gate evidence)
* `tests/tools/test_check_rco_pass_present_conformance.py` (gate evidence)
* `tests/tools/test_check_signing_package_routes.py` (gate evidence)
* `tests/tools/test_check_status_name_safe.py` (gate evidence)
* `tests/tools/test_idle_consensus_auto_merge_operator_gate.py` (gate evidence)
* `tests/tools/test_idle_consensus_draft_pr_history.py` (gate evidence)
* `tests/tools/test_standing_sign_receipt_replay_canary.py` (gate evidence)
* `tests/tools/test_wd_bridge_code_context.py` (gate evidence)
* `tests/tools/test_wd_bridge_mind.py` (gate evidence)
* `tests/tools/test_wd_mind_chain_query.py` (gate evidence)
* `tests/tools/test_wd_mind_full_runtime.py` (gate evidence)
* `tests/tools/test_wd_mind_sealed_owner_integration.py` (gate evidence)
* `tests/tools/test_wd_mind_selected_chain.py` (gate evidence)
* `tests/tools/test_wd_worker_lanes.py` (gate evidence)
* `tests/unit/test_charter_gate_policy_denylist.py` (gate evidence)
* `tests/contracts/conftest.py` (gate evidence)
* `tests/contracts/__init__.py` (gate evidence)
* `schemas/v3_13_0/policy_surface.v0.json` (gate evidence)
* `tests/conftest.py` (gate input or regression test)
* `tests/tools/test_bridge_pr_author.py` (gate input or regression test)
* `tests/tools/test_idle_consensus_auto_merge.py` (gate input or regression test)
* `tests/tools/test_merge_with_bridge_receipt.py` (gate input or regression test)
* `tests/tools/test_verify_magma_receipt.py` (gate input or regression test)
* `tests/tools/test_write_bridge_consensus_merge_receipt.py` (gate input or regression test)
* `tests/unit/test_idle_consensus_charter.py` (gate input or regression test)
* `tests/tools/test_verify_path_resolver_adoption.py` (reserved Stage-2 evidence)
* `tests/tools/test_runtime_read_path_probe.py` (reserved Stage-2 evidence)
* `tools/verify_path_resolver_adoption.py` (Stage-2 evidence)
* `tests/test_migrate_to_vector_root.py` (Stage-2 evidence)
* `tools/runtime_read_path_probe.py` (Stage-2 evidence)
* `tools/bridge_pr_author.py` (merge verdict input)
* `tools/pr_status_snapshot.py` (merge verdict input)
* `tools/bridge_rco_enrollment.py` (merge verdict input)
* `tools/rule12_grok_ledger_adapter.py` (merge verdict input)
* `tools/operator_path_exception.py` (merge verdict input)
* `tools/__init__.py` (merge verdict input)
* `tools/bridge_chain_source.py` (merge verdict input)
* `tools/bridge_diff_privacy.py` (merge verdict input)
* `tools/bridge_named_mutex.py` (merge verdict input)
* `tools/bridge_next_action.py` (merge verdict input)
* `tools/bridge_segment_chain.py` (merge verdict input)
* `tools/idle_check.py` (merge verdict input)
* `tools/idle_consensus_artifact.py` (merge verdict input)
* `tools/wd_grok_helper.py` (merge verdict input)
* `waggledance/core/idle_protocol.py` (merge verdict input)
* `waggledance/core/magma/evaluation_result.py` (merge verdict input)
* `waggledance/core/magma/schema_validation.py` (merge verdict input)
* `docs/architecture/HUMAN_APPROVAL*.yaml*`
* `docs/architecture/IDLE_PROTOCOL_V1.md` (protocol bounds)
* `docs/architecture/MAGMA_SUBSTRATE_AUDIT_2026_05_17.md` (intellectual-honesty audit)
* `docs/architecture/POLICY_SURFACE_V0.md` (charter-essential policy)
* `docs/architecture/IDLE_AUTONOMY_CHARTER.md` (this file — self-modification banned)
* `docs/architecture/IDLE_CONSENSUS_ARTIFACT_V1.md` (companion charter doc)
* `docs/architecture/BRIDGE_CONSENSUS_APPROVAL_V1.md` (consensus-approval contract — self-modification banned)
* `tools/idle_consensus_auto_merge.py` (the merge gate itself — self-modification banned)
* `tools/idle_consensus_to_pr.py` (the promotion gate that applies this charter — self-modification banned)
* `tools/merge_with_bridge_receipt.py` (receipt-bound merge executor — self-modification banned)
* `tools/check_bridge_changes_requested.py` (RCO-veto preflight — self-modification banned)
* `tools/bridge_accepted_queue_preflight.py` (accepted-queue visibility preflight — self-modification banned)
* `tools/check_rco_pass_present.py` (RCO-pass verifier — self-modification banned)
* `tools/check_promotion_eligible.py` (promotion-eligibility verdict gate — self-modification banned)
* `tools/write_bridge_consensus_merge_receipt.py` (bridge-consensus merge receipt writer — self-modification banned)
* `tools/verify_magma_receipt.py` (MAGMA receipt verifier — self-modification banned)
* `waggledance/core/idle_consensus_charter.py` (charter allowlist/denylist evaluator — self-modification banned)
* `waggledance/core/magma/demo_policy.py` (adversarial-corpus reference policy anchor — self-consistent-tamper guarded)
* `waggledance/core/magma/adversarial_corpus_eval.py` (adversarial-corpus evaluator/re-derivation anchor — self-consistent-tamper guarded)
* `waggledance/core/magma/adversarial_gate.py` (adversarial-corpus promotion gate re-derivation anchor — self-consistent-tamper guarded)
* `waggledance/core/magma/canonical.py` (MAGMA canonical digest primitive — self-consistent-tamper guarded)
* `waggledance/core/magma/receipt.py` (MAGMA receipt primitive — self-consistent-tamper guarded)
* `waggledance/core/magma/receipt_bundle.py` (MAGMA receipt-bundle primitive — self-consistent-tamper guarded)
* `tools/validate_synthetic_adversarial_corpus.py` (adversarial-corpus structural validator anchor — self-consistent-tamper guarded)
<!-- Gate-policy / gate-ops-tooling class (added 2026-06-25 after the #1387
auto-merge-bypass: an allowlist-clean gate-policy spec auto-merged without the
operator-sign because the free-text RCO safety-latch was misclassified. These
paths are OFF-ALLOWLIST BY CONSTRUCTION so an invariant-bearing / gate-authority
PR can never autonomous-merge — it is never reliant on a classifier-readable
latch. Narrow patterns only; ordinary docs/architecture/** stays allowlist-clean.) -->
* `docs/architecture/P1_PROVEN_SAFE_AUTOSIGN_CLASS_V1.md` (P1 auto-sign INVARIANT — operator signs the invariant)
* `docs/architecture/*PROVEN_SAFE_AUTOSIGN*` (P1 invariant, future versions)
* `docs/architecture/BRIDGE_EVENT_GATE_TAXONOMY_V1.md` (P2/D5 gate-authority taxonomy invariant)
* `docs/architecture/BRIDGE_EVENT_GATE_TAXONOMY*` (gate-taxonomy invariant, future versions)
* `docs/architecture/P3_CONTENT_IDENTICAL_REBASE_CARRYFORWARD_V1.md` (P3 consensus carry-forward INVARIANT — a merge/consensus-authority rule of the same class as P1/P2; #1394's own §6 expects this coverage — rco-2/rco-1 #1393)
* `docs/architecture/*CONTENT_IDENTICAL_REBASE*` (P3 carry-forward invariant, future versions)
* `docs/architecture/P4_SAFETY_SUBSTRATE_RFC.md` (P4 safety substrate invariant — operator signs the substrate bounds)
* `docs/architecture/P4_SAFETY_SUBSTRATE*` (P4 safety substrate invariant, future versions)
* `docs/architecture/P4B_POST_MERGE_CANARY_V1.md` (P4b post-merge canary invariant — operator signs the post-merge runtime guard)
* `docs/architecture/P4B_POST_MERGE_CANARY*` (P4b post-merge canary invariant, future versions)
<!-- NOTE: per-spec-number path-enumeration above is the DOWNGRADE-PROOF baseline (a
     path-denylist entry cannot be stripped by editing the target file — it lives in
     this charter, itself denylisted). It is intentionally NOT the whole story: a
     follow-up adds a CONVENTION catch-all (a self-declared gate-policy marker matched
     by evaluate_diff_content, WITH rco-1's anti-downgrade guard — marker REMOVAL is
     itself off-allowlist — plus a CI marker-presence test) so NEW gate-policy specs
     (P5/P6/…) are covered by construction without re-enumeration. Tracked as the
     gate-policy-marker-convention follow-up; enumeration stays as the belt to the
     marker's suspenders. — rco-1/rco-2/fable #1393 -->
* `tools/bridge_event_taxonomy.py` (gate authority classifier — self-modification banned)
* `tools/bridge_event_writer.py` (canonical Python bridge-event writer — self-modification banned; changes to the durable append boundary require operator review)
* `tools/check_proven_safe_autosign_class.py` (P1 proven-safe-class checker — self-modification banned)
* `tools/check_standing_consensus_sign_class.py` (9b standing-consensus-sign (a)/(b) classifier + admission — self-modification banned; the gate must not weaken the mechanism it grants nor auto-sign the PR that wires it)
* `tools/check_status_name_safe.py` (gate status-name linter — self-modification banned)
* `tools/auto_rollback_eligibility.py` (P4a auto-rollback eligibility verifier — self-modification banned)
* `tools/post_merge_canary.py` (P4b post-merge canary runner — self-modification banned)
* `tools/bridge_rule12_review_eligibility.py` (Rule 12 best-available-consensus review evaluator — self-modification banned; `tools/idle_consensus_auto_merge.py` calls it under the opt-in `review_policy="rule12"`, so it computes a merge verdict)
* `tests/tools/test_bridge_rule12_review_eligibility.py` (Rule 12 evaluator conformance anchor — self-modification banned; prevents an autonomous evaluator-and-test weakening)
* `tests/tools/test_rule12_gate_wiring.py` (Rule 12 gate-wiring conformance anchor — self-modification banned; locks the opt-in, default-legacy, fail-closed wiring cases)
* `tools/verify_bridge_consensus.py` (bridge-consensus 3-identity verifier — self-modification banned; defensive future-proof: the verifier logic currently lives in the already-denylisted `tools/idle_consensus_auto_merge.py`, this closes the standalone-file refactor path — rco-1 #1393)
* `tests/tools/test_verify_bridge_consensus_conformance.py` (bridge-consensus conformance manifest anchor — self-modification banned; prevents allowlist-clean edits from dropping required fail-closed consensus cases)
* `tests/tools/verify_bridge_consensus_conformance_corpus.json` (bridge-consensus conformance corpus anchor — self-modification banned; prevents allowlist-clean edits from weakening required fail-closed consensus cases)
* `tests/tools/test_check_promotion_eligible.py` (promotion-eligibility conformance anchor — self-modification banned; prevents an autonomous gate-and-test weakening)
* `tests/tools/test_bridge_accepted_queue_preflight.py` (accepted-queue visibility conformance anchor — self-modification banned; prevents an autonomous gate-and-test weakening)
* `tests/tools/test_standing_consensus_sign_class.py` (9b standing-consensus-sign conformance anchor — self-modification banned; locks the (a)-refused / (b)-admitted / missing-element-refused fail-closed cases)
* `tests/tools/test_bridge_event_writer.py` (canonical Python bridge-event writer conformance anchor — self-modification banned; prevents an autonomous writer-and-test weakening)
* `tests/security/p4c_corpus/validate_p4c_corpus.py` (P4c adversarial-corpus validator anchor — self-consistent-tamper guarded; an auto-merged edit could weaken the content-derived re-derivation / coverage enforcement — rco-1 #1392. Corpus CASE additions stay allowlist-clean so the corpus can be extended; only the validator anchor is protected.)
* `.env`
* `.env.*`
* `**/.env`
* `**/.env.*`
* `*secret*`
* `**/*secret*`
* `*token*`
* `**/*token*`
* `*credential*`
* `**/*credential*`
* `deploy/**`
* `deployment/**`
* `configs/deployment/**`
* `LICENSE`, `README.md`, `pyproject.toml` top-level (manual operator review)

## Denylist (code patterns)

Even within allowlisted file paths, an autonomous merge **must refuse** if the diff content matches any of these patterns:

* Changes to `auto_execute=False` or `operator_gate_required=True` constants in any schema or solver
* Changes that claim gate-skip or fast-track authority: `gate_skip=True`, `skip_gate=True`, or `fast_track_grants_runtime_authority=True`
* Changes to `DEFAULT_MAX_INSTANCES_PER_DAY` constant in `tools/idle_protocol_activate.py`
* Changes to `_safe_label`, `_sequence_errors`, or instance-chain logic in `tools/idle_protocol_activate.py`
* Changes to `verify_manifest` ok-check or canonical digest logic in `tools/verify_magma_receipt.py` or `waggledance/core/magma/`
* Changes to denylist or allowlist content in `tools/idle_consensus_to_pr.py` (self-modification ban)
* Changes to the three-identity / RCO-pass / head-binding verification logic in `tools/idle_consensus_auto_merge.py` (consensus-gate self-modification ban)
* Changes involving the canonical Python bridge writer identifier `bridge_event_writer` (rename/move defense for the writer and its conformance anchor)
* Changes that disable the adversarial-corpus promotion gate (T5b): flipping `require_adversarial_gate` to a `False` default, weakening `ADVERSARIAL_CORPUS_MIN_CASES`, or altering `verify_adversarial_corpus_gate` re-derivation/binding in `waggledance/core/magma/adversarial_gate.py` or `waggledance/core/autonomy_growth/auto_promotion_engine.py` (gate self-modification ban; opt-out is test-only)
* Changes to `PRIVATE_MARKER` constant or `_DO_NOT_LEAK` detection logic anywhere
* Changes that REMOVE existing `write_receipt_bundle` or `verify_manifest` calls

## Parallel conditions for autonomous merge

All eight conditions must hold. Failure of any one downgrades the PR to operator-review-required.

1. **Consensus**: soft or hard convergence reached in an idle-protocol instance (`waggledance/core/idle_protocol.detect_idle_convergence` returns `soft_convergence` or `hard_convergence`).
2. **CI green**: all required GitHub status checks pass.
3. **Receipt verified**: a MAGMA receipt bundle is written for the consensus and `verify_manifest` returns `ok=True` (via `waggledance/core/magma/receipt_bundle.write_receipt_bundle`).
4. **Rate limit**: the default UTC-day limit is 5. Explicit Rule 12 merges have no daily count limit.
5. **Mergeable clean**: GitHub reports `mergeable: clean` (no conflicts).
6. **Allowlist match**: every changed file path in the diff matches an allowlist entry.
7. **No denylist hit**: no changed file path matches the file denylist and no diff content matches the code-pattern denylist.
8. **Accepted queue visibility**: every retained accepted-v1 WAL or recovery marker is either absent or proven to be the exact same complete byte row already present in canonical bridge history. Any unresolved, changing, malformed, unavailable, or timed-out queue state blocks autonomous promotion and merge.

## Bridge-consensus approval path (2026-05-29)

The **Consensus** condition (#1 above) may be satisfied either by idle-protocol
soft/hard convergence **or** by a verified **three-agent bridge consensus**, per
the operator's 2026-05-29 directive (approvals via bridge consensus, not
per-action operator queries). The full contract is in
`docs/architecture/BRIDGE_CONSENSUS_APPROVAL_V1.md`; the gate
(`tools/idle_consensus_auto_merge.py`) enforces it fail-closed (enforcement
lands in Track T0b). In summary, a bridge consensus requires **all** of:

* **three distinct verified identities** — lead (`codex-lead-1`) + tools peer
  (`codex-tools-1`) build consensus, plus an independent `claude-rco-1`
  `RCO_PASS`; duplicate/missing/unverifiable identities or a 2-of-3 set fail
  closed;
* **RCO veto + RCO absence = no merge** — any `claude-rco-1`
  `finding`/`changes_requested` blocks; absence of an explicit `RCO_PASS` at the
  exact head also blocks (silence never default-allows);
* **head-exact binding** — all three approvals bind to the exact head SHA; any
  re-push invalidates them and requires re-consensus;
* the eight parallel conditions above, plus a **MAGMA receipt** recording the
  three identities + head SHA + `RCO_PASS` reference, re-derivable by a consumer.

This path governs **MERGE only**. It does **not** authorize the Stage-2 cutover,
which stays operator-signed (Rule 10 / escalation category 5) until a separate
future amendment.

## 2026-06-04 consolidated allowlist amendment

This amendment supersedes the narrower benchmark-docs-only proposal and keeps
the charter self-modification ban intact: this file remains on the file
denylist, so the amendment must be operator-merged.

The amendment expands the low-risk documentation surface to
`docs/benchmarks/**`, `docs/operations/**`, and `docs/security/**`, while
preserving all existing file denylist entries. It also narrows only the
privacy-canary code-pattern false positive for test fixtures under `tests/**`.
The same canary markers in non-test runtime, documentation, or data files still
block autonomous merge.

## Escalation categories (always operator-required)

The following always escalate to operator review regardless of consensus, even when the changed paths are in the allowlist. These mirror the five boundary categories in operator memory `feedback_codex_pre_approves_all_changes_2026-05-13`.

1. **Destructive filesystem or git** — `rm -rf`, force push, branch deletion, history rewrite, lock-file removal, RAM-disk operations.
2. **Credentials** — API keys, tokens, `.env`, key rotation, vault changes.
3. **External payment** — anything touching billing, Stripe, payment processors, paid third-party APIs.
4. **Unresolved write-scope conflict** — two agents claim overlapping write scope without bridge-resolved consensus.
5. **Legally / security sensitive** — license changes, atomic-flip cutover (per `CLAUDE.md` rule #10), security advisories, public-disclosure surfaces.

## Rule 12 review evidence

For Rule 12, include the full reviewed base commit in `payload.base` or `payload.base_sha` on approvals and withdrawals. If both fields are present they must agree. Keep the reviewed head in `payload.head`. After the base moves, review the new comparison and submit fresh evidence. A peer withdrawing an objection to an older head must identify that blocked head and the current base. A withdrawal alone never supplies an RCO approval. A standalone peer scan without a base cannot certify Rule 12 eligibility.

For Grok fallback, use the same reviewed_base for the request payload and the hashed prompt. The request requires payload.base even when payload.base_sha is present.

## Daily rate-limit details

The default limit is **5 autonomous merges per UTC day**. The explicitly selected Rule 12 merge policy retains the UTC count for audit without applying a daily cap. Its rate report uses `null` for `quota_total`. All other checks still apply. The draft gate retains its default limit. The counter resets at UTC midnight.

The autonomous-merge tool must increment the counter only on successful merge (not on DRAFT creation, not on refused merge). The counter is maintained in `docs/handoffs/idle_auto_merges_{YYYY-MM-DD}.md` (Slice 6 future) and cross-referenced in the receipt bundle of each autonomous merge.

An attempt after the applicable limit in the same UTC day is refused with `rate_limited` exit code; the DRAFT PR remains for operator review.

Scope of the counter (clarified 2026-10-28): `_count_daily_auto_merges` / `_is_auto_merge_event` in `tools/idle_consensus_auto_merge.py` count a bridge event only when its payload carries `auto_merged: true` or, as a legacy fallback, when it is a `done` event whose status contains `auto_merge`; a `message`/`merged` event that lacks both markers (the ordinary Rule 9a bridge-consensus record, including a merge executed under an operator's head-exact signature) is not counted toward this limit, and the code inspects no signature and does not verify that every such merge lacks the marker.

## Operator handoff

For every autonomous merge:

* The PR title is prefixed `[IDLE-CONSENSUS] <proposal_id>`.
* The PR body contains the full deliberation transcript (rounds 1..N) and a link to the local MAGMA receipt bundle.
* The PR is created as DRAFT initially; the autonomous-merge tool promotes it to ready and merges only after all parallel conditions hold.
* Each merge appends an entry to `docs/handoffs/idle_auto_merges_{YYYY-MM-DD}.md` with the PR number, consensus proposal ID, receipt-bundle path, CI status, and a one-line `git revert` command.

## Self-modification ban

This charter document is on the file denylist. Any PR that modifies `docs/architecture/IDLE_AUTONOMY_CHARTER.md` itself must be operator-merged. Agents cannot weaken their own gates.

The same ban applies to denylist edits inside `tools/idle_consensus_to_pr.py`, to the consensus-verification logic inside `tools/idle_consensus_auto_merge.py`, `tools/check_bridge_changes_requested.py`, `tools/check_rco_pass_present.py`, `tools/check_promotion_eligible.py`, and `tools/write_bridge_consensus_merge_receipt.py`, to `docs/architecture/BRIDGE_CONSENSUS_APPROVAL_V1.md`, and to operator-gate constants throughout the substrate. A bridge consensus can never self-approve a change to the gate that evaluates it — such PRs always operator-merge.

## Charter scope

This charter authorizes **automatic merges for idle-protocol consensus events and for verified three-agent bridge-consensus events** (see the bridge-consensus approval path above). It does not authorize:

* Automatic merges of operator-directed PRs (operator continues to merge those manually unless explicitly authorized).
* Automatic merges of dependabot PRs (separate operator policy may authorize batch handling).
* Automatic merges driven by sources other than idle-protocol consensus.
* Cron-driven idle-protocol activation (operator OS-level scheduling remains out-of-repo).
* Modification of this charter or any companion charter doc.

The charter is a **substrate-defensive permit** that explicitly enumerates the operator-authorized autonomy surface. Anything not explicitly allowed remains operator-gated.

## Revocation

The operator may revoke this charter at any time by:

* Reverting this file (the autonomous-merge tool reads it at runtime).
* Adding a `CHARTER_DISABLED` constant in `tools/idle_consensus_to_pr.py` (this constant addition is on the code-pattern denylist so it must operator-merge — that is the intended emergency-stop semantics).
* Direct bridge-message instruction to all active agents.

Substrate-defensive invariant: revocation must succeed even when the autonomous-merge tool is running.
