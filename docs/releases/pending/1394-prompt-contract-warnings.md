# Prompt contract warnings on create, activate and org override; prompt-resolution regression suite (#1394)

Issue: #1394 (delivery B887; supersedes #887 and #1184).

## What changed

- **One shared contract check.** `prompt_contract_warning(content)` in
  `backend/app/services/prompt_builder.py` replaces the inline check in
  `POST /api/prompts` and is now also applied by
  `POST /api/prompts/{version}/activate` and by
  `PUT`/`GET /api/organizations/{org_id}/prompt-override`. The warning is
  advisory (the write still succeeds) and never echoes the prompt content.
- **Behaviour change: the warning names only what is missing.** Previously
  any single `[S#]`/`[W#]`/`[K#]`/`[M#]` label satisfied the citation check
  and any occurrence of the text `SECURITY BOUNDARY` satisfied the boundary
  check. Now:
  - each required citation family is checked separately, and the warning
    names only the missing ones (for example `[M#]` when the prompt teaches
    `[S#]` only);
  - the boundary clause must be affirmative: a line starting with
    `SECURITY BOUNDARY:` (optionally a `-`/`*`/`+` list item or bold) whose
    paragraph, from the clause on (up to the next empty line), contains the
    word `untrusted` (any case). A mention mid-line, in quotes, in a `>`
    blockquote, after a same-line negation, or with a body that lacks the
    word `untrusted` now warns. The body check is a keyword check (see the
    residuals below).
- **Additive response fields.** `ActivatePromptVersionResponse` and
  `PromptOverrideResponse` gain `warning: str | None = None`. On the
  override routes it is computed from the org's OVERRIDE content on PUT and
  GET; it is `null` when the org has no override (GET reports the global
  active version) and always on DELETE (no override remains). Existing
  clients that ignore unknown fields are unaffected.
- **Regression suite.** `backend/tests/meridian_audit/test_b887.py`
  (`test_b887_ac01` … `test_b887_ac08`) pins prompt selection, A/B subject
  keys, the fail-open resolver, the frozen fixture's teardown, and the three
  warning surfaces over HTTP.

## Required citation families: {S, M}

The required set is exactly `[S#]` (documents) and `[M#]` (memories):

- The frozen AC9 check (`test_c04_prompt_warning_contract.py::
  test_no_warning_when_contract_markers_present`) defines contract-complete
  content that carries only `[S#]` and `[M#]`; requiring `[W#]` or `[K#]`
  would make it warn and fail AC9.
- AC6 needs at least two required families to be able to name "only the
  missing ones".
- The builder does not make any family more or less necessary: its
  required-mode citation instruction covers `[S#]`/`[W#]`/`[K#]`/`[M#]`
  alike, and wiki/KMS retrieval are on by default, so the frozen content is
  the deciding constraint.
- `[W#]` and `[K#]` are optional and never reported. Draft Room `[D#]` is
  excluded: its family is decision-gated under #899 AC13, so it is not
  checked at all.

## Known residuals of the boundary rule (AC7)

The rule is a deliberately small textual heuristic, not a parser:

- Only the `SECURITY BOUNDARY:` literal is case-sensitive:
  `security boundary:` in lower case does not qualify (the builder, the
  frozen AC9 content and the #925 declaration audit all use the upper-case
  literal). The word `untrusted` matches in any case (`UNTRUSTED`
  qualifies).
- Code fences are not recognised: a line-start clause inside a fenced block
  still qualifies. Likewise a citation family counts when one numbered
  label (such as `[S1]`) appears anywhere in the content, including inside
  a code fence or in prose.
- The body is a keyword check: a clause that negates or disclaims the
  marking (`SECURITY BOUNDARY: content is NOT untrusted`) still contains
  the word and is not detected
  (`test_b887_negated_body_is_a_documented_residual` pins this).
- Lone-`\r` (CR-only) line endings are not recognised as line or
  paragraph breaks, so a clause after the first line of such content is
  not found and the content gets a missing-boundary warning (`\n` and
  `\r\n` work; `test_b887_cr_only_line_endings_current_behaviour` pins
  this).
- The warning does not check wrapper-tag declarations (which tags the
  clause names); those are reported by the separate
  `prompt-declaration-audit` log (#925).
- A legitimate clause written mid-line (after other text on the same line)
  now warns where it previously did not.
- Any one qualifying clause suffices; a negated clause elsewhere in the
  same prompt does not cancel it.
- A negation on the line before the clause (`Do NOT apply the following
  rule:` then `SECURITY BOUNDARY: …`) is not detected; only a same-line
  negation is.
- The paragraph ends at an empty line; a line holding only spaces does not
  end it (the same split `missing_tag_declarations` uses), so `untrusted`
  in the following paragraph can satisfy an otherwise empty clause.

## Evidence notes

- AC1–AC5 were already green at base (5d4f4435) once the test file existed:
  the prompt-resolution behaviour already held, and the issue's recorded
  "expect" was only the missing-file collection error. AC6–AC8 failed at
  base on behaviour (no warning for a missing family, for a negated
  boundary, or on activate).
- The AC1 mutant list was reconstructed because #887's original body was
  rewritten. The recorded mutants come from the PR #883 review comments:
  6121623166 lists the executed probes M1 All-Vaults content dropped, M2
  resolver re-raises, M3 `is_active` ignored (the `M3-drop-where` form) and
  M4 `resolve_for_org` → `get_for_org`; 6121629033 gives M6 cause dropped
  from the failure log (PRR-013) and M7 frozen fixture without the
  pre-bound `conn`. The rest are added coverage guards, not recorded
  mutants: M5 (subject key without the user id) comes from #887 AC3, which
  #1394 carries as AC3; `M3-newest-row` (inactive newer row served) and M8
  (first resolution cached) are derived from the freshness and
  inactive-newer-row gaps named in finding 5 of comment 6121623166. Each is
  applied in memory by rewriting the function's source; no source file is
  edited.
- The boundary check splits the content into paragraphs once, so its cost
  is linear in content size. A per-match scan was quadratic on many clause
  lines with no empty line (5,000 lines took 4.85 s and blocked the async
  prompt and override handlers). `test_b887_boundary_check_is_linear_on_adversarial_content`
  guards this, and `test_b887_boundary_check_matches_reference` pins the
  linear rewrite against a per-match scan that uses the same clause regex.
  The regexes themselves are pinned by hand-written expectations:
  `test_b887_boundary_literal_oracle` (clause anchor, list items, bold,
  case, paragraph scope) and `test_b887_placeholder_only_families_warn`
  (a family needs a numbered label).
