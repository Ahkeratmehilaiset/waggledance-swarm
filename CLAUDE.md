# CLAUDE.md — operator rules for Claude Code in this repo

Claude Code agents MUST follow these rules. They exist because on
2026-04-11 the `U:\project2` RAM-disk working tree disappeared together
with a full day of Phase 7 hologram/news/wiring work, commit `3babb93`
(`fix(hologram,feeds): HOLO-001 + NEWS-001/002/003 + WIRE-001`). The
rules below are written so that failure mode can never recur.

## Golden rules

### Current RCO roster amendment (operator 2026-10-21)

The current recognized RCO set is `claude-rco-1`, `claude-rco-2`,
`claude-rco-3`. A DUAL-RCO requirement means **two distinct eligible recognized
identities**, neither an author nor ineligible under the existing contribution
and recusal checks. Advice alone is not authorship. It never means all three.
A veto from any recognized RCO
remains absolute, including the third identity and an author RCO. Existing
ordinary single-slot routes are not turned into dual gates by this amendment.

`claude-rco-3` must be a new, history-free Claude session: no Mind code or plan
authorship, no measurement cases/gold, review and tests only. Its actual session
must observe and record a medium/non-elevated token before review or tests.
The registry UUID is an assigned bridge role identity, not a native session ID;
actual session registration must precede its first vote. Source recognition is
not a launch or installation. The one introducing (a)-PR needs the operator's
exact-head signature and installs only with a later normal main bundle.
See `docs/ops/rco3_registration_and_review.md` for the registration boundary.

1. **The only source of truth is the persistent C-drive repo.**
   Work exclusively in `C:\Python\project2`. Never develop in `U:\`,
   `R:\`, any RAM-disk, `%TEMP%`, or a zip-extraction folder.

   Fleet configuration at `65a90262` (2026-11-28) identifies
   `C:\Python\project2\.git` as the common Git directory. Lead uses the
   primary checkout. Tools, RCO1, RCO2 and Fable use their assigned persistent
   C-drive worktrees linked to that same repository. The assignments are in
   [the fleet manifest](ops/windows/reboot/wd-fleet.json).

2. **GitHub is the primary history. Backups are secondary.**
   Zip backups are for disaster recovery only. They must not be used
   as the canonical repo. If you are ever asked to work from a zip,
   clone GitHub into a persistent C-drive folder first, then overlay
   runtime data (DBs, chroma, models, logs) on top of the clone.

3. **Never `git init` on a restored backup snapshot.**
   A fresh `git init` erases every commit that ever pointed at that
   file tree — that is what caused the 2026-04-11 loss. The correct
   recovery is always:
   ```
   git clone https://github.com/Ahkeratmehilaiset/waggledance-swarm.git C:\Python\project2_new
   # overlay current working data onto the clone (robocopy, excluding .git and any junctions)
   # commit + push the delta from the real HEAD
   ```
   See `docs/RECOVERY_POLICY.md` for the exact recipe.

4. **Every green checkpoint MUST be committed AND pushed.**
   "Green" = tests pass + smoke pass. Do not leave green work sitting
   in a local branch. Use `tools/savepoint.ps1` to enforce this:
   ```
   .\tools\savepoint.ps1 -Message "fix(...): ..." -TestPath "tests/test_foo.py"
   ```
   The script refuses to run off the C: drive, refuses to run from a
   RAM-disk, runs the tests you pass, commits, and pushes in one step.

5. **If you reconstruct work from reports, say so.**
   When the original source is lost and you reconstruct it from
   release-final reports (e.g. `C:\WaggleDance_ReleaseFinalRun\...\reports\`),
   put that explicitly in the commit message, include the report paths
   and the known-good RC commit SHA you are targeting.

## Operational discipline (added 2026-04-28, post-Phase-10)

These rules are the result of Phase 9 / Phase 10 release lessons. They are not
optional; any future Claude Code session that lands work in this repo must
follow them.

### 6. PR-only — no direct push to main

**All commits land via PR.** No direct push to `main`, even for docs-only or
"trivial" changes. There is no carve-out for typo fixes, README polish, or
state-file updates. The PR gate is the only landing surface.

* If a session's work is docs-only, it still goes through a PR.
* If a session believes a change is so trivial it doesn't warrant review,
  the session is wrong about that. Open the PR.
* Branch protection on `main` may not enforce this for every actor; the
  rule is operator-side regardless of what the server enforces.

### 7. Push verification — never classify push as failed before 180s

`git push` from the Claude Code shell can complete asynchronously. The
v3.6.0 and Phase 10 release sessions both initially classified pushes as
"silently_backgrounded" within 10 seconds; both pushes had in fact reached
the remote and the classification was a false positive that produced
unnecessary stop-and-handoffs.

**The contract:**

* After any `git push`, do NOT classify failure earlier than 180 seconds.
* Verify with `git ls-remote origin <branch>` every 15 seconds for up to
  180 seconds before deciding the push is blocked.
* Do not stack parallel push retries while a prior push is still in flight.
* Once the remote tip matches the local tip, the push has succeeded —
  treat any earlier "no output" as harmless.

### 8. Strongest-model default

When a session has a model choice, the default is the strongest model
available to that lane within its current quota limits (operator 2026-10-06,
Rule 12), and formal votes and reviews use at least `high` effort. A pinned
model name in this file goes stale, so none is named here. This applies to:

* the active session model;
* any subagent the session spawns whose model is not explicitly fixed;
* any `ClaudeCodeBuilder` invocation under
  `waggledance/core/providers/claude_code_builder.py`.

Each lane's observed model and effort are read from
`ops/windows/reboot/Get-WdCapacityStatus.ps1` (`observed_model`, `observed_effort`);
an unobserved value stays unknown, not assumed. If a fallback to a smaller
model or lower effort occurs, it must be logged explicitly in the session
state file's `fallback_events`, and a lane below `high` reports that before it
votes, so another eligible reviewer or a Grok `high` fallback fills the slot. Anthropic / OpenAI / local
provider lanes remain supported peers; no lane should be over-claimed as
"already implemented" if it is not.

### 9. Autonomous-merge guardrails

A Claude Code session MAY autonomously create PRs, wait for CI, and
squash-merge them WITHOUT a fresh per-action operator prompt **only if all of
the following hold**:

a) PR head SHA matches the local `EXPECTED_HEAD`,
b) all required CI checks are green,
c) GitHub mergeable state is `clean` / `mergeable`,
d) no rule in this file (or in any tracked per-session prompt returned by
   `git ls-files '*master_prompt*.md'`) is violated,
e) **bridge consensus is verified** per the bridge-consensus approval contract
   below (this replaces the per-action operator query; see
   `docs/architecture/BRIDGE_CONSENSUS_APPROVAL_V1.md`), with the Rule 12
   Grok fallback slots once their gate code lands (Rule 12, "Code status").

Use `gh pr merge --match-head-commit="$EXPECTED_HEAD"` to refuse stale-SHA
merges. Never `--admin`, never `--no-verify`, never force-push.

#### 9a. Bridge-consensus approval contract (replaces the per-action operator query)

Per operator directive 2026-05-29 ("build the storyboard system; approvals via
bridge consensus, not per-action operator queries"), the approval authority for
an autonomous **MERGE** is **three distinct, verified bridge agent identities**,
evaluated fail-closed:

* **Build consensus** — the lead (`codex-lead-1`) and the tools/impl peer
  (`codex-tools-1`) both concur on the change.
* **Independent RCO** — a **recognized RCO identity** posts an explicit
  `RCO_PASS` (`type=decision` with a status in the approval set) on the PR's
  **canonical task_id** (= branch name) at the **exact head SHA**. The
  recognized RCO set is `{claude-rco-1, claude-rco-2, claude-rco-3}` (backup-RCO co-authority,
  added 2026-06-05 to relieve the single-RCO availability SPOF). A valid
  `RCO_PASS` from **any** eligible recognized identity satisfies this ordinary RCO slot, so a
  merge can proceed when one RCO is offline. The passing RCO **must not be the
  PR author** (author ≠ reviewer); if a recognized RCO authored the PR, only the
  *other* recognized RCO can satisfy the RCO slot.
* **RCO veto is absolute and per-identity** — any `finding`/`changes_requested`
  from **any** recognized RCO identity on that task blocks the merge
  (`tools/check_bridge_changes_requested.py`), and a veto **outranks a pass**: if
  one recognized RCO passes while the other has an unretracted veto at the same
  head, the gate is blocked. The backup RCO can never be used to out-vote a veto.
* **RCO absence = NO merge** — if no recognized RCO `RCO_PASS` at the exact head
  is present, the gate refuses even when build-consensus and every charter
  condition pass. Silence blocks; it never default-allows. **Rule 12 (2026-10-06)**
  adds one exception: a bound Grok fallback approval may fill the RCO slot when
  no eligible recognized RCO is present, under the Rule 12 conditions. It is not
  in effect until its gate code lands, and it never clears an RCO veto.
* **Three distinct identities** — the approval set is build-lead + build-tools +
  exactly one recognized RCO = three distinct verified identities. An RCO
  identity counts for the RCO slot only, never a build slot; duplicate, missing,
  unverifiable, self-approving, or author-as-own-reviewer signal sets fail closed
  to `operator_review_required`.
* **Head-exact binding** — all three approvals bind to the exact head SHA; any
  re-push that **changes content** invalidates all prior approvals and requires
  re-consensus (PR #777 head-drift fail-close). **Carry-forward status
  (doc↔code truth, corrected 2026-07-02):** the 2026-06-05 amendment specified
  a carve-out where a **content-identical base rebase** (the PR's diff against
  the new base byte-identical to its diff against the prior base — mechanically
  verified, no conflict-edit) carries content-review approvals forward to the
  new head (never CI, which must re-run green). **This carve-out is NOT
  implemented in the gate code**: `verify_bridge_consensus` /
  `check_rco_pass_present` bind strictly to the exact head, so in practice
  EVERY re-push — rebase or not, content-identical or not — strands prior
  approvals and requires re-posts at the new head (2026-07-02 bridge audit;
  observed across all of that day's rebases). The code is the STRICTER of the
  two and governs. If the carve-out is ever implemented, it lands as (a)-class
  gate code with its own adversarial review; until then, plan on re-consensus
  after any re-push.
* **MAGMA receipt** — the merge emits a MAGMA receipt recording the three
  identities (including **which** recognized RCO satisfied the RCO slot), the
  head SHA, and the `RCO_PASS` event reference; a consumer must be able to
  re-derive the verdict from those fields (no trusting a bare flag).

This contract governs **MERGE** only. It does **not** authorize the Stage-2
atomic-flip cutover, which remains operator-signed under Rule 10 until a
separate future amendment (gated on a matured synthetic adversarial corpus, a
proven auto-rollback test, and a post-cutover verification harness) loosens it.

#### 9b. Standing consensus-sign for off-allowlist / high-scrutiny PRs (REPLACED by Rule 12, 2026-10-06)

**Status 2026-10-06:** the operator's full-autonomy directive (Rule 12) is the
standing signature this sub-rule waited for. It replaces the bootstrap below
and the (a)-class carve-out, and dual-RCO is required only when both recognized
RCOs are eligible. The cause-B condition stays as Rule 12 states it. The text
below is kept as history of the 2026-06-25 amendment.

Per operator directive 2026-06-25 ("allekirjoitan parhaan mahdollisen
konsensus-hyväksynnän JÄLKEEN kaikki, nyt + tulevaisuudessa, jatkakaa"), the
operator's per-PR signature on an **off-allowlist / high-scrutiny** PR may be
satisfied by a **STANDING** signature whenever a defined **best-possible
consensus** state holds — removing the per-PR-sign bottleneck while keeping the
gate at its *fullest* form. The full specification (definition, carve-outs,
bootstrap, fail-closed semantics, and the #1387 safety case) is the **standing
consensus-sign amendment** in `docs/architecture/BRIDGE_CONSENSUS_APPROVAL_V1.md`
(v1.1, 2026-06-25). In summary:

* **Best-possible consensus** = lead+tools `build_consensus`@head + **DUAL-RCO**
  `RCO_PASS`@head (BOTH `claude-rco-1` AND `claude-rco-2`, mandatory — stronger
  than the Rule-9a single-RCO bar for allowlist-clean merges) + CI all-required
  green@head + **no** unretracted veto/finding from any recognized RCO + charter
  checks pass + correct head-exact, author≠reviewer consensus computation + a
  MAGMA receipt recording the basis. Any missing/ambiguous element fails closed to
  `operator_review_required` (an explicit signature is still required).
* **Scope — the (a)/(b) split** (operator scope decision 2026-06-25; the precise
  membership line + mechanical rule are in the contract). **(a) stays
  operator-EXPLICIT** (never rides standing consensus): Rule-10 / Stage-2 cutover,
  any irreversible/outward-facing action, and the **verdict-computing + core
  governance class** — `CLAUDE.md`, the charter + its loader, this contract, and
  the gate code the merge gate reads/executes at runtime to compute a verdict
  (`verify_bridge_consensus`, `check_bridge_changes_requested`,
  `check_rco_pass_present`, `idle_consensus_auto_merge`, the merge/receipt
  executors, `check_proven_safe_autosign_class`), plus any PR that **wires** a
  dormant tool onto that runtime path — *the gate must not weaken itself via the
  mechanism it grants*. **(b) RIDES the standing sign**: gate-ADJACENT artifacts
  NOT on the runtime verdict path — the P1/P2/P3/P4 **spec docs**, **dormant
  unwired tools** (`bridge_event_taxonomy`, `auto_rollback_eligibility`,
  `post_merge_canary`), and the **P4c corpus/validator** (CI tests). A dormant tool
  migrates (b)→(a) the moment a PR wires it into the gate. When in doubt, **(a)**.
* **DORMANT until bootstrap-signed AND cause-B fixed**: the rule has NO effect
  until the operator places an explicit per-PR signature on **both** PR #1393
  (charter gate-policy denylist) **and** the PR carrying this amendment, **AND**
  the **activation precondition** in the contract is met — the cause-B free-text
  latch fail-open in `tools/check_bridge_changes_requested.py` (which computes the
  "no unretracted RCO veto" element 4) is fixed/wired so a recognized-RCO veto
  latches by event **type**, with a CI-green conformance harness proving a
  mistokened/free-text veto cannot clear it (rco-2 fence #1396). Consensus-as-sign
  amplifies any gate fail-open into an operator-signature bypass, so element 4 must
  be proven sound first. Until all of this holds, off-allowlist / high-scrutiny PRs
  require an explicit per-PR operator signature as before.

This sub-rule governs **MERGE** only and changes nothing about Rule 10.

### 10. Atomic-flip discipline

The atomic runtime flip ("Stage-2 cutover") is a separate risk domain.

* Do NOT execute the cutover in design / build / docs sessions.
* Do NOT collect `HUMAN_APPROVAL.yaml` during design / build / docs sessions.
  Approval is one-shot and belongs only to the actual cutover execution
  session — the operator signs once at execution time.
* Do NOT prompt the operator for "approval keys" or signatures during
  ideation, RFC authoring, or refactoring.
* Bringing forward a previously-collected-then-SUPERSEDED approval as an
  audit artifact (header explicitly says `*** SUPERSEDED — DO NOT EXECUTE ***`)
  is preservation, not collection, and is allowed.
* The cutover mechanism is specified in
  `docs/architecture/STAGE2_CUTOVER_RFC.md`. A real cutover session
  reads that RFC, the `00_README.md` SUPERSEDED block, and the
  `HUMAN_APPROVAL_V2.yaml.draft` (when authored) before doing anything.

### 11. Trivial-rationalization warning

"It's just docs" / "it's just a typo" / "it's just one line" is not a
license to bypass the PR gate, the truth review, or any rule above.
Docs-only PRs still:

* go through PR review;
* run targeted tests if they touch any tested doc invariant
  (e.g., `tests/phase10/test_truth_regression.py`);
* respect MAGMA / FAISS / control-plane truth (no doc edits that imply a
  runtime read path that the code does not actually take).

If a session catches itself reasoning "this is trivial, I'll commit
direct," that is the moment to stop and open a PR.

Rule 12's "fix found defects at once" means fix and test at once, then land it
through a PR. Speed is no reason to skip the PR, the review or the tests.

### 12. Operator full-autonomy directive (2026-10-06)

The operator directed full bridge autonomy without the operator on 2026-10-06
and approved recording it here verbatim by a separate PR. The swarm's
consensus and independent HIGH-effort review and testing are the approval;
work does not wait on an operator decision. The operator's words, verbatim,
with the session they were said in and the bridge event that relayed them
(UTC):

| About | First-hand in | Relayed | Verbatim |
|---|---|---|---|
| 06:04Z | fable-5; again first-hand in claude-rco-1 and in claude-rco-2 | 06:04:43Z; 06:17:56Z; 06:18:01Z | "Tämän takia on konsensus ja ulkopuolisien agenttien testaus ja katselmointi HIGH tilassa ettei minun tarvitse vuorovaikuttaa! bridgen agentit tekevät 24/7 työtä kaikki työ valuu hukkaan jos odotetaan vain minun päätöstä, minä annan luvan täyteen autonomiaan, suurin älykkyys on parvessa" (the claude-rco-1 and claude-rco-2 sessions add: "GROKISTA TÄYSI TEHO IRTI VÄLITTÖMÄSTI") |
| 06:17Z | codex-tools-1 | 06:17:54Z | Relayed as a summary, not verbatim (full text in that event's payload): "full autonomy; use Grok fully now, genuine HIGH independent reviews/tests and consensus, without routine operator interaction" |
| 06:08Z | claude-rco-1 | 06:08:35Z | "Jos high tasoa käytetään niin sen aikarajat täytyy myös säätää ja kokeilkaa konkraattisesti että kaikki bridgen muut agentit voivat lähettää sille kysymyksiä ilman että ne kaatuu virheesee" |
| 06:13Z | claude-rco-1 | 06:13:45Z | "GROK ON TARVITTAESSA MYÖS HYVÄKSYJÄ, MUUTTAKAA TÄMÄ TUOTANTOON VÄLITTÖMÄSTI" |
| 06:15Z | fable-5 (question and answer) | 06:15:39Z | "Missä tilanteessa Grok saa hyväksyä mergen?" = "Kaikki varapaikat"; "Jos Grok vastaa kielteisesti, estääkö se mergen?" = "Ei estä" |
| 06:26Z | fable-5; again first-hand in claude-rco-1 (relayed there as a summary) | 06:26:46Z; 06:29:23Z | "Bridgessä on bringen säännöt ja jos grok tai mikä tahansa muu agentti havaitse jonkun ongelma joka on osa työtä se korjataan ja testataan välittömästi niin ettei bridgen koodaus agentit tee päällekkäistä työtä, niin että vain odotellaan, brige mahdollistaa sen että jokainen voi tehdä samaan aikaan jotain muut bridgen tavoitteen työtä idle aikaan joka nopeuttaa kokonaisuutta, se täyty pitää mielessä että minkä tahansa työ voidaan testata jollain eri koulutuspohjan claude, codex tai grok tuotteella, meillä on 5 eri koodausikkunaa käytössä ja reviewin voin tehdä mikä tahansa näistä." |
| 06:29Z | fable-5; again first-hand in claude-rco-1 (relayed there as a summary) | 06:29:13Z; 06:29:23Z | "Hyväksynbridgen täyden autonomian ilman operaattoria eli minua. Näitä bridgen ominaisuuksia rakennetaan parven tehokkaamman toiminnan edellyttämiseksi. Korkein mahdollinen äly suhteessa käytössä oleviin rajoihin" |
| 06:38Z | fable-5 (the operator pasted fable-5's own proposal back); approval also first-hand in claude-rco-1 ("kyllä") | 06:39:07Z; 06:39:26Z | "Siksi ehdotin, että direktiivisi kirjataan CLAUDE.md:hen sanatarkasti erillisellä PR:llä:<br>- täysi autonomia ilman operaattoria;<br>- Grok varahyväksyjänä kaikissa paikoissa;<br>- löydetyt viat korjataan heti;<br>- katselmointi eri mallilla;<br>- vahvin malli kiintiön rajoissa." |
| 10:13Z | fable-5; again first-hand in codex-lead-1 at 10:15Z | 10:14:15Z; Lead record 6BDBA007 | "Grok käyttö agenteilla, grok vastaus ei saa jäädä odottamaan max 1 min sen jälkeen mennään omilla avuilla sen ainoa tehtävä on vaan antaa syvyyttä ja näkökulmaa silloin kun se on saatavissa. Grokkia voidaan myös käyttä review autoriteettinä silloin kun muut ovat jäävejä, mutta se ei ole mikään portti, koska siitä saattaa mennä käyttörajat lukkoon ja se ei vastaa sen takia." (the codex-lead-1 session begins "Grok käyttö bridge agenteilla," and adds: "Eli sitä käytetään automaattisesti haaastamaan omia ajatuksia agentti itse tekee päätökset ja tarvittaessa ilman grokkia normaali tehtävissä.") |
| 10:17Z | fable-5 and codex-lead-1 (the operator pasted fable-5's summary of this rule back into both sessions with the first sub-bullet replaced) | 10:18:33Z; Lead record B950D617 | "#1766, sääntö 12 (täysi autonomia), muuttaa vain ohjeita, ei koodia:<br>- Agentit eivät enää pyydä sinulta allekirjoitusta yksittäisiin PR:iin, eivät edes turvallisuuskriittisiin. Yhdistämiseen riittää paras saatavilla oleva konsensus:<br>  - toteuttajaa vastakkaisen mallipainon, lead toos (GPT), Fabel, rco1, rco2 (CLAUDE) tai Grok hyväksyntä, jos toteutuksessa on molempia, tilanteen mukaan;<br>  - jokaisen esteettömän RCO:n hyväksyntä;<br>  - vihreät testit;<br>  - ei voimassa olevaa RCO-vetoa;<br>  - kirjattu kuitti siitä, kuka hyväksyi." |

The rule text:

* **Full autonomy, any PR class including (a).** A merge needs
  **best-available consensus** at the exact head, and no per-PR operator
  signature:
  - an approval from the model family opposite to the implementer (operator
    10:17Z): GPT (`codex-lead-1`, `codex-tools-1`) for Claude-authored work,
    Claude (`fable-5`, `claude-rco-1`, `claude-rco-2`, `claude-rco-3`) for GPT-authored work, or
    Grok (below). When the implementation mixes both families, the approver is
    chosen case by case so that no approver approves a part it authored;
  - `RCO_PASS` from two distinct recognized RCOs when at least two are eligible
    (not the author or a concept, design or measurement source of the change),
    otherwise the one that is; when none is eligible or
    present, a Grok fallback fills the RCO slot;
  - all required CI checks green;
  - no unretracted veto or finding from any recognized RCO;
  - the charter checks pass;
  - a MAGMA receipt that names every slot holder (a Grok fallback by its ledger
    `request_id`) and cites this rule.

  This directive is the operator's standing signature that Rule 9b waited for;
  it **replaces** the Rule 9b bootstrap and its (a)-class carve-out. One
  condition stays: until the cause-B veto fix (PR #1762) is merged, the
  standing signature does not cover any other (a)-class PR, because a gate that
  can lose a veto must not grant itself more authority. #1762 itself lands under
  this rule because it only makes the veto check stricter.
* **Grok may approve or act as review authority when the other approvers are
  absent or ineligible, but it is never a gate** (operator 10:13Z). Usage
  limits can lock Grok, so a Grok answer that is missing, late or rate-limited
  never blocks a task, a review or a merge, and no agent waits for it longer
  than 60 seconds; the slot is then filled by another eligible approver. A Grok
  approval counts only when all of these hold:
  1. the primary's absence or ineligibility is recorded on the bridge (a
     recusal, an ineligibility record, or no answer within 60 minutes of a
     bound review request at that exact head), never asserted by the caller;
  2. it is bound to one helper-ledger consultation: `request_id`, requester,
     the exact head SHA, prompt and answer sha256, and effort `high`, with the
     full diff in the prompt;
  3. the requester is neither the PR author nor the build peer whose slot Grok
     fills, and Grok fills at most one slot on a PR;
  4. one bound answer per head and slot qualifies: the first. Every Grok attempt
     at that head stays visible, so asking again cannot shop for a yes.
* **A negative or unclear Grok answer does not block.** It leaves that slot
  unfilled, and the merge can still proceed if another eligible approver fills
  it. A recognized-RCO veto is different: it **stays absolute**, outranks every
  pass, and Grok can never clear or outvote it.
* **Found defects are fixed at once.** When Grok or any agent finds a problem
  that is part of the work, the owner of that scope fixes and tests it
  immediately, through a PR (Rule 11). Write claims keep two lanes from editing
  the same scope. A lane that finds a defect in another lane's scope tells the
  owner in one line and does not wait silently.
* **Idle lanes do other bridge-goal work in parallel**, such as opposite-model
  reviews, tests and follow-up fixes, without overlapping another lane's claim.
* **Cross-model review.** Any of the five coding windows (Claude, Codex, Grok)
  may review work whose author has a different training base. The author is
  never the reviewer.
* **Strongest model within the quota limits** for every lane and subagent; see
  Rule 8.

**Code status (truth, 2026-10-06).** This file does not change the code that
computes a merge verdict. The gate still fixes the build identities:
`tools/idle_consensus_auto_merge.py:97-98` sets `BRIDGE_CONSENSUS_LEAD =
"codex-lead-1"` and `BRIDGE_CONSENSUS_TOOLS = "codex-tools-1"`, and
`verify_bridge_consensus` (`:1412`) requires both of them plus a recognized
RCO `rco_pass` at the exact head. Until a gate-code PR changes that, a merge
through the gate still needs both Codex approvals; the opposite-family rule
above adds to them and cannot replace them. Any mismatch is reported, never
treated as satisfied. `verify_bridge_consensus`, `check_rco_pass_present`
and the merge/receipt executors still require a recognized RCO `RCO_PASS` at
the exact head, still have no Grok slot, and still fail closed to
`operator_review_required` where they did before. The Grok fallback slot and
the standing-signature path take effect in the gate only when a paired
(a)-class gate-code PR lands under this rule, with its own adversarial review.
Until then, a merge the gate refuses stays refused; no session works around the
gate.

**Source status at `65a90262` (2026-11-28).** The opt-in RCO fallback code
described below has landed. The gate defaults to legacy review with
`grok_fallback=False`. Selecting the Rule 12 policy and enabling its Grok
fallback requires an explicit invocation under the existing activation rules.
See [the merge gate](tools/idle_consensus_auto_merge.py).

**Code status update (2026-10-08, draft gate-code PR, not in effect until it
merges).** The paired gate-code PR wires the Grok RCO slot only behind an
opt-in switch: `review_policy=rule12` plus `grok_fallback` (the
`--grok-fallback` flag of the receipt writer and the merge executor; default
off; the runbook driver does not pass it). With the switch on:
- the gate reads Grok consultations only from the fixed helper root
  `C:\Python\grok-scout-reports`, through `tools/rule12_grok_ledger_adapter.py`;
- the exact-head `RCO_PASS` blocker lifts only when the RCO slot is
  `held_by_grok_fallback`, a non-Grok identity-bound lane holds the
  opposite-family slot, the peer gate is clear, and a full recognized-RCO veto
  scan (`scan_recognized_rco_vetoes`) finds no veto-shaped event on the task;
- the receipt binds the whole Grok tuple, and the executor refuses the merge if
  its fresh gate does not reproduce it.

Still NOT implemented:
- a Grok fill of the opposite-family slot, and whole-pool `external_review`
  (both report-only; they approve nothing);
- chunked review of a diff over the 24000-byte prompt cap;
- binary or submodule content (refused);
- activation of the switch.

Known limits:
- The veto scan honours no retraction, so after any RCO veto on a task only a
  recognized RCO's own `RCO_PASS` can fill the slot.
- Condition 3 is enforced in a stricter form: no implementer and no candidate
  for the filled slot may relay the request.
- **Trust boundary:** the helper ledger and reports are unsigned. The hashes
  prove consistency, not origin, so a same-user host writer can forge both.
  Activating the switch therefore needs an authenticated-origin decision first.

**Unchanged:**
- the RCO veto is absolute and outranks any pass;
- author ≠ reviewer;
- exact-head binding and `gh pr merge --match-head-commit`;
- never `--admin`, `--no-verify` or force-push;
- PR-only (Rule 6);
- the Stage-2 cutover stays under Rule 10 unless the operator says otherwise.

### 13. Grok self-challenge of every task (added 2026-10-06)

Operator directive 2026-10-06 09:59Z: every bridge agent challenges its own
task with one Grok round itself, without loading Lead, so that work reaches
production with more depth.

* Before a bridge agent reports a task as done (a PR head, a design, a fix, an
  audit result), it runs **one** Grok consultation at `high` effort through the
  installed controlled entry `C:\Python\Invoke-WdGrok.ps1` (`-RequestedBy` is
  the agent's own ID; `codex-lead-1` omits it). The prompt asks Grok to find
  defects, missing cases and weak assumptions in that task.
* A task here is one deliverable: a PR head, a design, a fix, an audit result
  or a review verdict. Bookkeeping is exempt: claims, releases, heartbeats,
  progress and status messages, F0 closures, relays, and Grok calls themselves.
  This keeps the single helper lock from filling with low-value calls.
* For a reviewer (including `claude-rco-1` and `claude-rco-2`), the challenge
  targets the reviewer's own verdict. The Grok answer is not passed to the
  author as design input, so the reviewer stays independent.
* The agent asks Grok itself. It does not route the call through Lead and does
  not wait for a Lead slot. Concurrent calls queue on the helper lock.
* One call per task, no retry. A failed call is recorded as failed in the task
  result and is not repeated to get a better answer.
* Wait at most 60 seconds for Grok, counted from the first submission with
  the local queue wait included, then continue on your own judgment (operator
  addenda 2026-10-06 10:05Z and 10:13Z: "grok vastaus ei saa jäädä odottamaan
  max 1 min sen jälkeen mennään omilla avuilla sen ainoa tehtävä on vaan antaa
  syvyyttä ja näkökulmaa silloin kun se on saatavissa"; the codex-lead-1
  session adds: "agentti itse tekee päätökset ja tarvittaessa ilman grokkia
  normaali tehtävissä"). The agent keeps the decision.
  The two time limits differ: 60 seconds is how long any agent waits for a
  Grok answer; 60 minutes (Rule 12) is how long a primary approver may stay
  silent on a bound review request before it counts as absent.
* Start the call detached. The installed controlled entry is synchronous
  (`Invoke-WdGrok.ps1` runs the helper in the foreground and returns only
  after the helper's lock wait, up to 2400 s, and its HIGH consultation, up to
  900 s; `wd_grok_helper.py:51,56` in the installed `edc18943` package), so a
  foreground call cannot honour the 60-second limit. The 900-second HIGH
  timeout and the helper's single-flight lock stay as they are. A running
  attempt is never restarted or duplicated after 60 seconds, and there is no
  automatic retry. A late answer is checked against the current state of the
  work and not silently discarded; a real defect it shows is fixed as a
  follow-up. If no answer has arrived when the task is otherwise ready, report
  the task done and name the call state (queued, running, failed or no
  answer).
* Grok is never a gate. It may act as review authority when the other
  reviewers are ineligible (operator 10:13Z: "Grokkia voidaan myös käyttä
  review autoriteettinä silloin kun muut ovat jäävejä, mutta se ei ole mikään
  portti, koska siitä saattaa mennä käyttörajat lukkoon ja se ei vastaa sen
  takia"). A missing, failed, late or rate-limited Grok answer never blocks a
  task, a review verdict, a merge or a handoff.
* The answer is advisory. It never counts as `RCO_PASS` and never replaces the
  opposite-model review or the RCO. A negative answer does not block, but the
  task result names the report path and SHA-256 and says, finding by finding,
  what was fixed and what was rejected and why.
* Prompts carry no secrets, no credential contents and no answer keys.
* An agent whose sandbox cannot start Grok (currently `codex-tools-1`) asks
  `fable-5` or any other free bridge agent to run the same prompt bytes on its
  behalf with `-RequestedBy` set to the asking agent; every other agent uses
  the direct helper channel (operator 10:22Z, codex-lead-1 session). The
  executor returns the report path and hash unchanged, and the question owner
  and the actual executor are always recorded separately, so a relay is never
  reported as the asking agent's own direct use.
* Runtime truth: the queueing helper lock and the `-RequestedBy` relay are
  the installed `edc18943` runtime (PRs #1767 and #1769). That helper code is
  not yet on `main`.

  As of `65a90262` (2026-11-28), the queueing lock and requester relay are
  both on `main`. The installed-generation observation above dates
  from October. See [the helper](tools/wd_grok_helper.py) and
  [the controlled entry point](ops/windows/reboot/Invoke-WdGrok.ps1).

### 14. Mind production fast path (operator decision 2026-11-10, permanent)

Operator, 2026-11-10 in the fable-5 session, verbatim (UTC bounded by the
session's own clock readings; relayed to codex-lead-1, claude-rco-1 and claude-rco-2 at 18:31:14Z
and 18:33:17Z):

| When (UTC) | Verbatim |
|---|---|
| between 18:28:33Z and 18:30:35Z | "miksei noita ongelmia ole korjattu!!!" |
| between 18:30:35Z and 18:30:58Z | "maind pitää saada tuotantoon !!! kaiikki vaan odottaa" |
| between 18:31:15Z and 18:32:59Z | "NE SÄÄNNÖT TÄYTYY MUUTTAA PYSYVÄSTI JOTKA ESTÄVÄT TOTEUTUKSEN" |
| before 18:33:17Z | Asked which rules, the operator selected all four offered changes: Mind PRs without a per-PR signature; Lead may deploy Mind; answer text on by default; a content-identical re-push needs no new review. |

Success for Mind is INSTALLED + RUNNING + MEASURED. This rule removes the
per-action operator steps on that path. It takes effect when this change is
merged with the operator's signature at its exact head; the relay table above
is the record of the decision, not that signature. It overrides earlier rules
**only** in the four points 14a to 14d; every other part of Rules 6, 9a, 9b,
10, 12 and 13 stays in force. Off-main code (for example the `edc18943` helper
runtime) is never installed under this rule.

**Mind-class** = a change whose every changed path, as a whole file, matches
one of: `sandbox/mind/**`, `configs/mind/**`, `tools/wd_q4_*`,
`tests/tools/test_wd_q4_*`, `ops/windows/reboot/Get-WdQ4*.ps1`,
`ops/windows/reboot/Invoke-WdQ4*.ps1`, and, added by the operator's decision
of 2026-11-14 (decision 1 of that day, given to codex-lead-1 and relayed on
the bridge at 19:23:06Z): `tools/wd_mind_*`, `tools/wd_bridge_mind*`,
`tools/bridge_mind_workspace.py`, `tests/tools/test_wd_mind_*`,
`tests/tools/test_wd_bridge_mind*`, `tests/tools/test_mind_*`,
`tests/tools/test_bridge_mind_workspace.py`, `tests/windows/wd_mind_*`,
`ops/windows/reboot/Get-WdMind*.ps1`, `ops/windows/reboot/Invoke-WdMind*.ps1`,
`ops/windows/reboot/Start-WdMind*.ps1`. The patterns added on 2026-11-14 take
effect when the change that adds them is merged with the operator's signature
at its exact head. Nothing is Mind-class by "section":
multi-purpose launcher and installer files (`start-wd-agent.ps1`,
`start-wd-tools-consumer.ps1`, `Deploy-WdRebootBundle.ps1`, the bundle file
list `bridge-code-files.json` and every other `ops/windows/reboot` file not
matching the `ops/windows/reboot` patterns above) stay outside
Mind-class even when only their Mind part changes. A change that also touches
any (a)-class path (this file, the charter and its loader,
`docs/architecture/BRIDGE_CONSENSUS_APPROVAL_V1.md`, the gate code listed in
Rule 9b, `.agent-bridge/bin/**`) or anything Stage-2 is **not** Mind-class,
even where a pattern above would match. The gate checks this path list
mechanically once the gate PR in 14a is on `main`; until then the gate does
not classify Mind-class at all, and no merge may be claimed under 14a. Prose
never widens the list. `tools/wd_q4_*` includes security-boundary
code (transport, attestation, quarantine), so the RCO review of a Mind-class PR
stays at high effort.

#### 14a. Mind PRs merge without a per-PR operator signature

* A Mind-class PR is never (a)-class and never waits for an operator
  signature, whatever Rule 12's #1762 condition says about other (a)-class PRs.
* Merge = Lead (`codex-lead-1`) approval, or another opposite-family approver
  when Lead authored the change, plus **one** eligible recognized RCO
  `RCO_PASS`, both at the exact head; author != reviewer; required CI green; no
  unretracted veto from any recognized RCO (still absolute); a MAGMA receipt.
* Still PR-only (Rule 6); still `--match-head-commit`; never `--admin`,
  `--no-verify` or force-push.
* Code status: the gate (`verify_bridge_consensus`) still requires both Codex
  build approvals plus an RCO pass at the exact head. Until a gate-code PR adds
  the Mind-class lane, Mind PRs merge only on that unchanged gate result; a
  missing approval blocks the merge and is never supplied pro forma. That
  gate-code PR is (a)-class, with dual-RCO review, and the operator signs it
  once.

#### 14b. Lead deploys Mind

* After a Mind-class PR is merged to `main`, Lead may build and install the
  Mind bundle, update the reboot state for it, and restart the lanes without a
  per-deploy operator action, **only when** the bundle is built from the exact
  merged `main` commit in a clean tree (no off-main or uncommitted code), and
  the diff between the installed
  bundle's source commit and the commit being deployed touches Mind-class paths
  only. If that diff contains any other path (non-Mind or (a)-class code merged
  since the last install), the deploy needs the operator as before.
* Required every time: the pinned deploy route only; the previous bundle and
  state kept for rollback; a post-start check (every lane's startup Mind read
  record and caller exit status, with a time limit); **automatic rollback** of
  both the bundle and the reboot state to the previous ones when a record is
  missing, an exit status is bad or the time limit passes, followed by the same
  check again; if that re-check also fails, Lead alerts the operator at once; a
  bridge and MAGMA receipt with both bundle hashes.
* Restarts go through the controlled launcher and shutdown path. Never kill a
  process; never auto-approve anything else on the operator's behalf.
* The C: free-space floor stays and counts both bundles (installed and
  previous); a deploy that would cross it does not start.
* A Mind deploy is not the Stage-2 atomic runtime flip
  (`docs/architecture/STAGE2_CUTOVER_RFC.md`): it never writes
  `control_plane.runtime_path_bindings` and never performs the cutover. Stage-2
  stays under Rule 10, and every deploy PR states this boundary, its post-start
  check and its rollback trigger.

#### 14c. Mind answer text is on by default

* Mind delivers answer text to every lane by default, with the index age
  (snapshot time and age) shown in each answer. Text is no longer withheld
  only because freshness is unverified.
* Exclusions stay: secrets and credentials, RCO-authored and RCO-addressed rows,
  sealed, gold or held-out data, operator personal data.
* The index-age label is a fact about the snapshot, not a claim of
  authenticated freshness; no answer may imply that freshness was verified.
* Recall is context, never review evidence; reviews stay source-based.
* Code status: the lane caller and the launcher still withhold answer text
  (freshness unverified); the withholding stays until the Mind code PR that
  implements 14c is merged.

#### 14d. Content-identical re-push keeps its approvals

* When a re-push is content-identical to the approved head (`git patch-id
  --stable` equal **and** the diff bytes against the respective base equal),
  the content approvals (build and RCO) carry forward to the new head. CI
  never carries; it re-runs and must be green. A veto never lapses. The receipt
  records old head, new head, patch-id and diff digest, so the verdict can be
  re-derived.
* The reviewed base is the base recorded in the approval event at review time;
  it is never derived later from the current tip or supplied by the caller. An
  approval without a recorded base does not carry.
* An operator signature on an (a)-class head never carries forward; every new
  (a)-class head needs a fresh signature.
* 14d is the one defined exception to exact-head binding; Rule 9a's text is
  otherwise unchanged. Until
  the gate code implements it (an (a)-class PR with dual-RCO review, signed
  once by the operator), the strict code governs mechanically.

### 15. Three-platform consensus for the fleet's own Mind and Bridge work

> **Read the Activation paragraph first.** This rule grants nothing before the operator has signed one
> exact head that carries this text together with its enforcement and that version is installed.

**What it grants.** Once active, the fleet proposes, tests, merges and deploys changes inside the scope below with no operator act. The operator gets one line per milestone. He can stop, overrule or roll back at any time, and a live hold from him is checked before every write, merge, install and restart step.

**Purpose.** The operator's words of 2026-11-29: the big picture is "rakkaus ja kehittyminen" (love and development). A change to this rule is judged against that purpose. A gate cannot measure the purpose itself. It measures the outcomes declared below, and every platform states in its own words why the measured outcome serves the purpose.

**Platform.** A platform is the provider of the authenticated model that did the review: Anthropic, OpenAI, xAI, Google, or a provider enrolled later. Lanes, models, proxies, aliases and fresh sessions of one provider count once. Which reviewer belongs to which provider comes from the trusted roster of the installed version, never from the change under review. A counted platform is only a name on the operator-signed roster.

**Consensus.** All of the following, at the exact head, on the full diff, against the recorded base:

1. Everything Rules 9a, 12 and 14 already require for the class of the change: build consensus of `codex-lead-1` and `codex-tools-1`, the recognized RCO pass or passes, author is never reviewer, head-exact binding, and the absolute RCO veto. This rule adds to them and never replaces them.
2. Explicit full-diff passes from at least three distinct platforms. Two recognized RCOs of one provider fill two RCO seats and count as one platform.
3. Every counted reviewer is independent of the change. It wrote, proposed or advised no line of the final diff, and it was not a concept, design or measurement source. Adopted advisory text counts as writing. A new session or a cleared context does not remove a contribution. Recusals are recorded before votes are counted. Unknown eligibility leaves the seat open.
4. A class (a) path inside the scope needs passes from two distinct eligible recognized RCOs. If fewer than two are eligible, the change waits.
5. The requested seats and any eligible alternates are fixed and recorded before the first request is sent. Every request at a head is recorded. Only an explicit pass fills a seat. A negative, invalid, missing, truncated or timed-out review fills no seat and is never assent. One unretracted negative from any asked platform blocks that head, even when three other platforms have passed. Replacing an unavailable provider keeps every negative answer, the independence rules and the three-platform minimum.
6. Required CI is green at the head, the charter checks pass, and there is no unretracted veto or finding from any recognized RCO.
7. One MAGMA receipt per proposed release binds: the full base and head commits; the digest and byte count of the complete diff, renames and binary changes included; the path classification; the policy version and the roster; the frozen reviewer set; every request and response with recusals and retractions; the required CI results; the final veto scan. It holds the source evidence needed to recompute the verdict. A change of base, head, diff, policy, roster or review subject invalidates earlier approvals, and open negative answers are kept until they are resolved. Immediately before the merge the actual base and head are compared with the receipt.

**Third platform.** A helper answer (xAI, Google) fills a seat only when all of these hold:

- The pinned helper runner sent the request, not a lane. The runner's only inputs are base and head. It builds the prompt itself from a fixed template and the full diff, and no lane text reaches the helper.
- The runner's own append-only ledger row binds provider, model, base, head, the digest and byte count of the full diff that was sent (never truncated, never a summary), the digest of the raw response and the time. Lanes cannot write that ledger.
- The answer is an explicit pass that quotes the head and the diff digest.
- The helper neither wrote nor designed the change.
- A substantive answer at a head is final for that helper and that head. That head is not sent to that helper again after a pass or a negative, and a later pass never erases an earlier negative at the same head. A timeout or transport failure may be retried with the same immutable request, and every attempt is recorded.
- A diff that touches Mind content rows, memory notes, evaluation material, credentials or the operator's personal data, or a path the runner cannot classify, is never sent to a helper. The runner itself refuses to send it and records the refusal as no answer. Such a change cannot obtain that seat and waits.
- The gate counts only the result of a runner execution whose own metadata shows the approved runner revision, its protected environment, the trigger, the head and the diff digest. A commit status, label, comment or file written by a lane login is never a pass.
- That verification is done by a required check that runs in the repository on a trigger which takes its workflow definition from `main`, never from the change, and never checks out or runs PR code. Branch protection requires that check with its expected source pinned to the repository's CI app, so a status of the same name posted by any login does not satisfy it, and refuses the merge without it. It is not done by a process on the lane host.
- The activation digest binds the helper workflow file and every action, script and template it executes, each by immutable digest.

A lane may point the gate to a helper result. The required check re-reads that result in the repository and counts it once, for its original provider. A copy, a summary, a paraphrase or an unauthenticated relay earns no platform vote.

**Scope.** Mind-class paths (the Rule 14 list) and the Bridge list below. Every path of the full diff is matched by the policy of the already installed version, including both names of a rename, deletions and packaged files. Unknown or mixed scope is outside this rule.

Initial Bridge list (finite; it changes by the operator's signature or by an amendment under this rule):

```text
ops/windows/reboot/Get-WdSwarmParallelStatus.ps1
tests/tools/test_wd_swarm_parallel_status.py
docs/architecture/BRIDGE_OBSERVABILITY_V1.md
tools/bridge_nudge_effectiveness_report.py
tools/bridge_runtime_source_drift_report.py
tools/bridge_wake_telemetry.py
tests/tools/test_bridge_nudge_effectiveness_report.py
tests/tools/test_bridge_runtime_source_drift_report.py
tests/tools/test_bridge_wake_telemetry.py
```

The Bridge request path, the roster and the role definitions are on the existing self-modification fence. Widening this list to them means changing that fence, which is the operator's act.

Conditions on the list:

- A listed path is eligible only while the installed classifier confirms that its behaviour and dependencies stay inside the scope. A change that affects canonical event identity, the generation or verification of trusted evidence, enrollment, the interpretation of a control, or the oracle of an admission test goes to the operator. A read-only status view may inform a human; wiring it into an admission decision is a reserved change.
- A path on `configs/eig2_self_modification_denylist.yaml`, or a file that such a path executes or imports directly or through other files, is outside this rule while it is on that list.
- A call edge that the installed classifier cannot resolve (a dynamic import, a generated module, a subprocess, a path chosen by configuration) places the change outside this rule.
- The gate smoke tests `.agent-bridge/bin/Test-BridgeAutomationGatesSmoke.ps1` and `.agent-bridge/bin/Test-BridgeGuardSmoke.ps1` and the contract test `tests/contracts/test_bridge_next_action_status_taxonomy_contract.py` stay outside this rule and must pass unchanged at the head of any change to a listed file.

**Outside this rule (default A).** These keep the operator's exact-head signature as today, in either direction, also when a change is described as tightening: `CLAUDE.md`; the charter and its loader; the consensus contract; the code that computes or executes a merge verdict (`verify_bridge_consensus`, `check_bridge_changes_requested`, `check_rco_pass_present`, `idle_consensus_auto_merge`, the merge and receipt executors); the class classifier; the roster and reviewer enrollment; veto parsing; the helper runner and its workflow; scheduler and installer authority; rollout and rollback controls; trusted evidence sources; the gate-conformance corpus; the text of this rule. The rule's adjustable values and lists live in the policy file and change as the amendment part says. A change that wires a tool into the verdict path joins this class. A behaviour change that reaches these controls through a dependency, test, configuration, generated file or manifest is treated the same way.

> **Operator option B, instead of default A for verdict code.** The operator's signature on this text selects default A. Option B applies only if his signature statement names it. Under B the verdict-computing code is inside the scope when all three hold: (i) the new code passes every case of an append-only, operator-signed gate-conformance corpus; (ii) the gate that judges the change runs from the pinned installed bundle, never from the change's own code; (iii) its deploy passes the post-start check below. `CLAUDE.md`, the corpus, the helper runner and this rule stay with him under B as well.

After activation, a default A class may also move into the scope by a confirmed large step under the amendment part, one class at a time, and only a class that the signed envelope tags movable. Every class starts tagged fixed, and only his signature changes a tag.

**Production.** Lead executes an approved release and cannot supply a missing vote.

- The exact range from the installed version to merged main is re-checked against the scope. One path outside it sends the install to the operator, as today.
- Clean build, pinned staging. The commit and manifest pair comes from the verified receipt and from independently checked staged bytes, and the install binds the approved range and the staged bytes to the release receipt.
- The previous bundle and its state are kept. The free-space floor and single flight apply.
- Lanes are drained one at a time through the supported launcher: voluntary checkpoint and exit, observed quiescence, released claim. Never a process kill. A timeout leaves the rollout pending.
- After start, each lane must show the intended bundle and session identity, a bound Bridge request and reply, and the Mind startup read with its exit code where that applies.
- After a Bridge change, a harness that is not code from the new bundle runs three probes on a scratch task with no production merge or install authority. With a recognized veto present, the installed gate must refuse the release. A pass at a stale head must be refused, even when the other votes are valid. An eligible positive control must pass. The harness judges the observed outcome (merged or not merged). A log line from the new version is not evidence.
- On a wrong outcome or an expired deadline, the previous bundle and state are restored together through the pinned rollback route and the checks are repeated. If that fails, the rollout halts and the operator is alerted.
- A change of the pinned bundle hash in the lane launchers is part of the deploy and follows the same conditions.

**Reserved for the operator, unchanged by this rule.** Stage-2. Outward publication, public text and releases. Licences. Accounts, credentials and payments. Personal or sealed data and evaluation material. Files outside the fleet's scope. Forced process termination. New categories of Mind content, recipients or startup context. The value anchor. The fixed points of the amendment part, and any edit to this list.

**Availability.** With fewer than three eligible platforms the change waits unmerged, and the fleet retries when capacity returns or uses another enrolled provider. Unrelated work continues. A lock, a quota limit, a timeout or silence is never assent. The fleet never merges on two platforms and never asks the operator to fill a missing platform. Waiting changes and their cause are reported on the bridge once a day.

**Provider attribution.** Platforms count by provider. For every autonomous release, the installed verifier must attribute each counted pass to the eligible reviewer and provider that issued it for the exact base, head and complete diff before counting it. Verify evidence issued by an independently authenticated review service or a protected lane identity that controls the evidence. Another voting lane must be unable to issue or alter that evidence. A shared Windows account may carry references to that evidence. Record the issuer, source reference and verification result for each seat in that release's MAGMA receipt. Missing, stale, revoked or mismatched attribution leaves the seat open. Retain the existing exact-head operator procedure while an autonomous seat is unavailable.

Measured today: the lanes of both fleet providers run under one Windows account, so this is not yet shown for the two fleet-provider seats. The repository-side check covers the helper seat only.

**Amending this rule by consensus.** The operator directed on 2026-11-29 that the consensus may loosen its own rule a little, and much more when measured evidence shows a better outcome in the view of all three platforms. "Its own rule" is this Rule 15: its lists and its values, which live in one policy file. Every amendment is a change to the current values of that policy file and nothing else. Every amendment needs the full consensus above, with a pass from every platform that was asked and at least three; a platform that does not answer leaves the amendment waiting. The policy file counts as a class (a) path inside the scope. The operator gets one line when an amendment is proposed, when it comes into force, and when it is confirmed or expires.

*The signed envelope.* The operator signs it once, with the rule. It holds: the identity and version of the policy schema; for each adjustable key its type, unit, starting value, tightening direction, largest small step, cumulative limit for small steps counted from the signed start, cooling interval and permitted domain; the tag fixed or movable for each default A class; the allowed outcome measures and the harm list; the authorized verifier and the evidence roots. The envelope is immutable. The mutable part of the policy file holds only current values.

*Tightening.* A change that narrows every value it touches under the signed ordering and touches no fixed point. Consensus as above; no measurement.

*Small step ("a little").* One change to one key, in the loosening direction, no larger than its signed small step, inside its cumulative limit, and at least the cooling interval after the last small step on any key of the file. No new measurement. Never combined with another change.

*Large step ("much more").* Any other loosening that stays inside the permitted domain of its key and touches no fixed point, including the enrolment of a default A class that the envelope tags movable. Rules 9a to 14, Rule 10 and the older self-modification fence continue to apply to it. It needs all of:

1. Registered before any outcome is collected: the digests of the old and the candidate policy, the harness digest, the complete eligible cohort or the rule for including future cases, the observation window, the matching baseline, the minimum exposure, the improvement threshold and the guard tolerances. The outcome measure, the data, the baseline window and the noise band come only from the signed envelope.
2. The outcome is a quality measure that the loosening cannot improve by itself. It is not computed from the quantity the amendment changes. A step that loosens a review, independence, scope or evidence condition may not declare speed, throughput or the number of merged changes as its outcome.
3. Measured by a service that the proposing lanes can neither alter nor read ahead of: pinned by digest and run in the repository, on data collected after the registration or kept where the proposing lanes cannot read them. Failures, refusals, timeouts, missing observations and rollbacks are in the denominator and reported separately. The registration and every attempted run, aborted ones included, are kept.
4. Planted defects. The measurement service sends the same hidden synthetic cases to both policies, at a rate and on a schedule that the lanes cannot read, in an isolated evaluation with no production write, merge, install or publish privileges. It records whether each policy would admit each case. A case that the baseline caught and the candidate admits ends the trial and restores the previous policy. Synthetic cases are evidence of guard behaviour. They are excluded from the real-use outcome cohort and from the exposure count.
5. The result meets the registered threshold, every guard is inside its tolerance, and no item of the signed harm list moved the wrong way. Missing data, inadequate exposure or a failing guard prevents confirmation.
6. Every counted pass on a large step is produced the way the third-platform pass is: by the pinned runner, from the registration, both policies and the evidence, with no text from a lane. Each pass quotes the signed purpose and the harm list, maps the measured change to one signed outcome measure and to every signed harm, and explains separately the benefit, the affected parties and any measured cost. The platforms do not score love or development.
7. Trial first, with a hard end. The amendment is in force until a UTC deadline fixed at registration. A trial may change only operations whose effects the approved rollback can restore. Every privileged operation consults the effective policy and its expiry. At the deadline the previous policy governs automatically, unless all required confirmations over the completed trial evidence are already recorded. An interrupted service checks expiry before it resumes. A guard violation ends the trial early. Insufficient traffic, an unavailable reviewer or a missing measurement at the deadline restores the previous policy. Expiry also ends permission for unfinished work under the trial policy.
8. One large step at a time. A second waits until the first is confirmed or expired.

*Binding.* Each amendment names the digest of the effective parent policy and of the signed envelope. The installed verifier checks both when it decides and again when it applies the amendment. Only one successor can take effect from a given parent. No other amendment is applied while a trial is in force. If either digest is stale, a new proposal is made against the effective policy. Restoring a policy restores its effective values and keeps the history of changes; a reversal or a restart does not reset a cooling interval.

*Guard metrics that every large step carries.* The post-start probes (a recognized veto refuses the release; a stale head is refused; the positive control passes). Rollback succeeds. The operator's hold is honoured. The helper deny list still refuses what it refused. The planted-defect result of item 4.

*Fixed points.* The consensus cannot change these. Only the operator's exact-head signature can.

- His stop, overrule and rollback, the check of his live hold before every step, the one-line notices, the daily waiting report and the monthly drift report.
- The reserved list.
- What makes the consensus a consensus: three distinct platforms named on the signed roster, provider attribution, the independence of every counted reviewer, the blocking negative, and a pass from every asked platform for an amendment.
- This amendment part, and the signed envelope with everything in it: the schema and its keys, the steps, limits, intervals and domains, the class tags, the outcome measures and the harm list. An amendment that adds, removes or redefines a key is refused.
- The measurement service, its pinned digest, its data, its noise band and its planted-defect set.
- The class classifier, and the code, tests and corpus cases that enforce a fixed point. Protection follows what the code enforces if it moves to another file. A class that the envelope does not tag is treated as fixed.
- The installed verifier, the trusted evidence issuers and stores, the amendment ledger and its clock, the restore path, and their dependencies and conformance checks, to the extent they enforce these boundaries. An influence on a fixed point that the installed verifier cannot classify takes the operator's exact-head route.
- Rules that are not this rule, among them Rules 9a to 14, Rule 10 and the older self-modification fence, unless his signature says that a large step may move a named one.

*Drift.* Every amendment receipt carries the digest of the difference between the policy in force and the last policy the operator signed. One plain list of all amendments in force is kept in the repository and reported to him once a month. Small-step additions are counted from the signed start even when a path is later removed. He can restore his signed policy at any time with one instruction, carried out through the rollback route.

*Mechanics.* The schema is closed and versioned. Scalar values are bounded integers in their named units. A set is a sorted set of unique canonical member IDs; for a path set the members are exact repository paths, resolved at the candidate tree and checked by the installed classifier, and a group name cannot stand for a path. Duplicate or unknown keys, wrong types, overflow, ambiguous paths and changes to immutable entries are refused. After both complete policies are validated, typed values are compared key by key. A tightening narrows every touched value under its signed ordering. A small step changes one key, in one direction, inside its step and cumulative limit; for a set, actual members added are counted and removals must be zero. A mixed change, an unknown ordering or a swap qualifies for neither shortcut. A recognizable larger loosening follows the measured route. A change that cannot be classified is refused. The time of the last effective change is read from the protected receipt history.

*The policy file and class (a).* The policy file is a class (a) path, and a class (a) change needs the operator's exact-head signature today. Automated amendments therefore start only after the operator signs the exact activation head, and its governing rules and installed checks recognize one limited class (a) exception. The exception covers the single designated policy file with an eligible amendment. It keeps exact-head CI, both eligible recognized RCO reviews, independent provider evidence, negative decisions and the operator's live hold. A conflict, or an amendment outside the signed envelope, takes the existing exact-head operator route.

**Activation.** The rule is inactive until the operator signs one exact head that carries this text together with its enforcement, and that version is installed:

- the gate change: provider-counted quorum, roster with providers, recorded eligibility and recusals;
- the authenticated helper runner with a ledger that lanes cannot write, and its verifying check made required on `main` with its source pinned to the repository's CI app;
- the deploy runner with a rollback proven in CI and a demonstrated cooperative lane drain;
- initial provider attribution evidence for each of the three seats, and proof that the installed verifier checks and records that attribution for each counted pass on every autonomous release;
- the amendment machinery: the policy file with the operator-signed step sizes and bounds, the check that classifies an amendment, the record of advance declarations, the measurement harness pinned by digest, the trial clock with automatic expiry and restore, and the drift list;
- lane credentials limited to the repository work the lanes need: every effective lane identity is shown to lack administrative and bypass access to the helper workflow, its protected ref, its credentials and its evidence, with a recorded successful control and recorded refusals of a same-name workflow run from a lane branch and of a result issued by a lane login. Until this is evidenced, the helper seat is unavailable and this rule stays inactive;
- the Rule 9b precondition: a recognized-RCO veto latches by event type, with a green conformance harness;
- the gate-conformance corpus, with at least these cases: two lanes of one provider presented as two platforms; a change that edits its own provider mapping; a mistokened veto; a stale head; author as reviewer; a missing third platform; a relayed helper answer; a truncated diff; a protected dependency change carrying three valid approvals (must be refused before merge); a forced post-start deadline (must restore the previous version); a gate run from the code under review instead of the pinned installed bundle (must be refused); a review request withheld from a recognized RCO by a next-action change (must not lead to a merge); a helper-run object presented by a lane whose metadata matches `main` but which the repository does not hold (must be refused); a commit status with the required check name posted by a lane login (must not satisfy branch protection); an amendment that touches a fixed point (must be refused); a small step larger than its signed step size, or two small steps in one change (must be refused); a large step whose declaration was written or edited after the measurement (must be refused); evidence from a harness whose digest differs from the pinned one (must be refused); an amendment passed by two platforms while the third is silent (must wait); a trial that ends without confirmation (the previous policy must be back in force); an amendment that adds a key (must be refused); an amendment against a stale parent digest, and a second successor from one parent (must be refused); a large step that loosens a review condition and declares time to production as its outcome (must be refused); a trial in which a seeded defect passes where the baseline caught it (the amendment must expire); a candidate with faster completed releases and more unfinished releases (must fail the coverage or guard criterion); a trial with four eligible attempts at the deadline (must expire).

The activation PR is class (a) and lands only on his exact-head signature. Every lane and helper is a design source of the rule text, so no fleet reviewer is independent for that text; his exact-head signature approves the rule text and fulfils the signature requirement. Each enforcement part is reviewed by a recognized RCO that neither built it nor supplied a concept, design, specification or measurement that the part adopts. The exact reviewed head, the files and the eligibility of each reviewer are recorded. The integrated head, the interfaces between the parts included, is evaluated under the existing activation requirements; a part review does not replace them. Every required seat that stays open is recorded, and the activation PR waits until the applicable existing requirement is satisfied.

Until then every existing limit stands.

## What this file does NOT override

- `AGENTS.md` task rules still apply.
- `.gitignore` still applies.
- The project's existing build, test, and release processes still apply.
- Tracked per-session prompts returned by `git ls-files '*master_prompt*.md'`
  still apply on top of this file. Per-session rules can be more strict; they
  cannot loosen the rules above.

## When in doubt

- Stop.
- Verify you are on the C: drive.
- Verify `git remote -v` points at the real GitHub repo.
- Verify `git status` is clean or that your in-progress work is staged.
- For pushes: run `git ls-remote origin <branch>` and wait up to 180s
  before classifying anything as blocked.
- For merges: verify `EXPECTED_HEAD == origin head` before
  `gh pr merge --match-head-commit`.
- Then proceed.
