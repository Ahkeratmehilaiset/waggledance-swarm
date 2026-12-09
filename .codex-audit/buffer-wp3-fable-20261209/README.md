# WP-3 B: adversarial truth table for Rule 14d carry-forward (fable-5, evidence only)

Rule source: `CLAUDE.md` on origin/main a69ae768, Rule 14d (content-identical re-push) and Rule 9a
(exact-head binding; the strict gate code still governs until 14d is implemented). This folder holds
no gate code and changes no approval; it is an independent oracle for Gemini's
`tools/measure_rule9a_carry_forward.py`.

## Run

```
python -I -B carry_forward_truth_table.py --out out --tmp C:/Python/wd-test-tmp/wp3
```

Builds 18 synthetic Git histories in a temp folder (removed afterwards), evaluates each with the
reference oracle and writes `out/truth_table.json`. Exit 0 = every row matches its expectation.

## Oracle (fail closed, first failing reason wins)

1. recorded reviewed base present (else `no_recorded_base`); all four commits exist (else `<name>_missing`)
2. recorded base is an ancestor of the approved head, and still an ancestor of the current main tip
3. new base = merge-base(main tip, new head); it must descend from the recorded base
4. `git patch-id --stable` of diff(recorded base, approved head) == of diff(new base, new head)
5. those two diffs are byte-identical with
   `git diff --binary --full-index --no-renames --no-ext-diff --no-textconv --no-color -U3`
6. new head tree == clean `git merge-tree --write-tree --merge-base=<recorded base> <new base> <approved head>`
7. constant: CI never carries, operator signature never carries, a veto never lapses

## Table (git 2.54.0.windows.1)

| case | eligible | reason | same patch-id |
|---|---|---|---|
| main-only refresh by merge (update-branch) | yes | content_identical | yes |
| main-only refresh by rebase | yes | content_identical | yes |
| two refreshes, approved head vs newest | yes | content_identical | yes |
| main inserts a line above the PR hunk in the same file | no | diff_bytes_differ | **yes** |
| content change with same stable patch-id (dedent a Python line) | no | diff_bytes_differ | **yes** |
| binary content change | no | patch_id_differs | no |
| mode change only (chmod +x) | no | patch_id_differs | no |
| manual conflict edit | no | patch_id_differs | no |
| conflict resolved to the PR side (-X ours) | no | patch_id_differs | no |
| evil merge: extra edit outside the PR | no | patch_id_differs | no |
| evil merge: reverts a main change | no | patch_id_differs | no |
| non-main parent with the same content as main | no | patch_id_differs | no |
| main rewritten after review | no | main_rewritten_recorded_base_not_on_main | n/a |
| missing recorded base | no | no_recorded_base | n/a |
| recorded base not an ancestor of the approved head | no | recorded_base_not_ancestor_of_old_head | n/a |
| approved head object missing | no | old_head_missing | n/a |
| net-zero extra commits, then refresh | yes | content_identical | yes |
| new content elsewhere | no | patch_id_differs | no |

## Points for Gemini and Lead

* Patch-id alone is unsafe: two rows keep the same stable patch-id while content or context changes
  (whitespace ignored, line numbers ignored). The byte check is what rejects them.
* The literal "diff bytes equal" includes hunk headers, so a main change that only shifts line
  numbers in a PR file is ineligible. That is the conservative reading; loosening it is a rule
  decision, not a tool choice.
* Diff options must be fixed and recorded (`--binary --full-index --no-renames`, no textconv, object
  diff not worktree); the receipt should store them with the diff digest.
* The base must be the recorded one; the new base is merge-base(main tip, new head). A head that
  merged a non-main branch with identical content still fails, because its new base stays old.
* Step 6 (mechanical replay) found no reachable case beyond steps 4 and 5 here; it is kept as a
  guard against evil merges whose diff could match.
* Net-zero history (commit plus revert) is eligible by content; flag if Lead wants history checks.
