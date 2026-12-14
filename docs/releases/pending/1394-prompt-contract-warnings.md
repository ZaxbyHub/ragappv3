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
    paragraph (up to the next empty line) contains `untrusted`. A mention
    mid-line, in quotes, in a `>` blockquote, after a same-line negation, or with a
    body that does not mark content untrusted now warns.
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

- Case-sensitive: `security boundary:` in lower case does not qualify (the
  builder, the frozen AC9 content and the #925 declaration audit all use
  the upper-case literal).
- Code fences are not recognised: a line-start clause inside a fenced block
  still qualifies.
- Only the word `untrusted` is checked, so a phrase like "not untrusted" in
  the clause paragraph still qualifies.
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
- The AC1 mutant list (M1–M8) was reconstructed from the PR #883 review
  comments 6121623166 and 6121629033, because #887's original body was
  rewritten: M1 All-Vaults content dropped, M2 resolver re-raises, M3
  `is_active` ignored (two forms), M4 `resolve_for_org` → `get_for_org`, M5
  subject key without the user id, M6 cause dropped from the failure log
  (PRR-013), M7 frozen fixture without the pre-bound `conn`, M8 first
  resolution cached. Each is applied in memory by rewriting the function's
  source; no source file is edited.
- The boundary check splits the content into paragraphs once, so its cost
  is linear in content size. A per-match scan was quadratic on many clause
  lines with no empty line (5,000 lines took 4.85 s and blocked the async
  prompt and override handlers). `test_b887_boundary_check_is_linear_on_adversarial_content`
  guards this, and `test_b887_boundary_check_matches_reference` pins
  equivalence with the per-match scan.
