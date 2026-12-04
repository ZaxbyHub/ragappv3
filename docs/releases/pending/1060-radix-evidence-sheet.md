# fix(frontend): lift @radix-ui/react-dialog to ^1.3.1 (#1060)

## What changed

- `frontend/package.json` / `frontend/package-lock.json`:
  `@radix-ui/react-dialog` `^1.1.23` → `^1.3.1` (the pin PR #1212 added
  because 1.2+ broke the evidence-sheet e2e spec).
- `frontend/e2e/k08-evidence-sheet-snap.spec.ts`: the sheet locator now
  word-matches the description id (`[aria-describedby~="evidence-sources-desc"]`)
  instead of exact-equality matching, and a new #1060 AC1 test asserts the
  real-primitive contract — dialog role, composed `aria-describedby` list,
  Evidence heading, "Sources (1)" tab, and PRODUCT-ENH-10 focus return to
  the citation chip anchor after Escape. A second test covers the mobile
  sessions sheet's accessible name and description.
- `frontend/src/pages/ChatShell.tsx`: the PRODUCT-ENH-10 close-and-restore
  logic moved into a shared `closePaneAndRestoreFocus` callback, and the
  mobile evidence `SheetContent` now consumes Escape via Radix's
  `onEscapeKeyDown`. Radix's DismissableLayer swallows Escape at
  document-capture with `preventDefault()`, which stood the window-level
  handler down whenever the sheet was mounted — so focus return never
  actually ran on the mobile drawer. The sheet now closes and restores
  focus itself; the desktop-aside path is unchanged. Both mobile
  `SheetContent`s also gain `aria-labelledby` pointing at their real
  `SheetTitle` ids (see Known caveats).
- `.github/dependabot.yml`: removed the `@radix-ui/react-dialog`
  `>=1.2.0` ignore entry PR #1212 parked for this issue.
- `frontend/src/pages/ChatShell.test.tsx`: the Sheet mock now forwards
  `onEscapeKeyDown` (as Radix DialogContent does), and a new unit test
  drives the mobile sheet's own escape path — preventDefault, pane close,
  and focus return to the citation chip anchor.

## Why

Issue #1060 (Workstream P, PR 2 of 2): WHEN the frontend lock resolves
`@radix-ui/react-dialog` to 1.3.1 or later, the chat evidence sheet must
render after the citation chip is clicked. The 8/8 e2e failures at 1.3.1
were not a missing sheet — the Playwright a11y tree showed the `dialog`
with its Evidence heading and Sources tab — but selector brittleness:
radix-dialog 1.2.0 added multiple-`aria-describedby` support, composing
the ids into a space-separated list, so the exact-match
`[aria-describedby="evidence-sources-desc"]` stopped matching. Writing the
focus-return assertion for the new AC exposed the second, real defect:
PRODUCT-ENH-10's focus restore was dead on the mobile sheet because Radix
consumed the Escape key before ChatShell's window-level listener.

## Migration steps

None. `npm ci` picks up the new dialog version from the lockfile; the
Sheet component API (`frontend/src/components/ui/sheet.tsx`) is unchanged,
and the dependabot hold removal just lets minor/patch radix bumps ride the
npm-minor-patch group again.

## Known caveats

- Anything that exact-match queries `aria-describedby` on Radix content
  will break on 1.2+ the same way this spec did. Within the e2e tier the
  only such consumers were `k08-evidence-sheet-snap.spec.ts` and
  `ui-layout.geometry.spec.ts` (both now word-matching with `~=`), plus the
  ChatShell source that *sets* the attribute. App-wide, however, about 30 dialogs and
  sheets (26 source files with an id-overriding `DialogDescription` /
  `SheetDescription`, e.g. `ConfirmDialog`, `ClearChatDialog`,
  `QualityReportDialog`, `DraftExportDialog`, `DraftPromoteDialog`,
  `VaultMembersPanel`, `CanvasPage`) override the Description id and pass an
  explicit `aria-describedby` to their content.
- Dangling IDREF at 1.3.1: when a Description is present, Radix appends its
  own generated `descriptionId` to the content's `aria-describedby`. Because
  those ~30 dialogs override the Description's DOM id, the appended id
  matches no element, so their `aria-describedby` carries a second,
  dangling IDREF (for example `evidence-sources-desc radix-_r_3p_`). Screen
  readers ignore an unresolved id, so this is harmless in practice, but it
  is invalid ARIA. Cleaning it up app-wide (drop the id override and the
  explicit `aria-describedby`, or stop overriding the Description id) is a
  follow-up, not part of this PR.
- Related accessible-name fix: the two ChatShell mobile sheets (evidence
  and sessions) override the `SheetTitle` id without a matching
  `aria-labelledby`, so Radix's own `aria-labelledby` pointed at its
  generated title id and the dialogs had no accessible name. Both
  `SheetContent`s now set `aria-labelledby` to the real title id, and the
  e2e spec asserts `toHaveAccessibleName` / `toHaveAccessibleDescription`
  (an `aria-describedby` attribute assertion could not fail, since the sheet
  locator already requires it).
- Behavior change from the lockfile dedupe: the bump collapses duplicate
  `@radix-ui/react-dismissable-layer` / `focus-scope` copies app-wide. Escape
  pressed inside a `Select` or `Popover` that is open within a `Dialog` or
  `Sheet` now closes only that inner popup; previously it also closed the
  enclosing dialog.
- The jsdom tier mocks the Sheet (`ChatShell.test.tsx`), so the
  real-Radix dialog semantics and focus-return contract are covered only
  by `frontend/e2e/k08-evidence-sheet-snap.spec.ts` — it must keep
  running in the Playwright CI job. ChatShell's escape wiring is now also
  unit-covered (`ChatShell.test.tsx` drives the mocked sheet's
  `onEscapeKeyDown`), but the real primitive's behavior is still
  Playwright-only.
- Verified at resolved `1.3.1` (8 legacy tests + the #1060 AC test + the
  sessions-sheet accessible-name test pass); versions beyond 1.3.1 inherit
  the same word-match contract. The earlier "1.1.23 baseline 8/8" figure was
  not re-verified and is not claimed here.
