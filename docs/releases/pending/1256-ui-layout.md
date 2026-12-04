# UI layout fixes — Activity tray clears the composer, evidence pane collapses the session rail, long names truncate, pinned account links

Issue: #1256 (ui-layout; vision UI/UX pass findings U-01, U-04 to U-10)
PR: (this PR)

## Activity tray (U-01)

- On /chat the composer publishes its top edge as the `--composer-clearance`
  CSS variable (viewport bottom to composer top, +8px; removed on unmount).
  The tray anchors at `max(10rem | 13.5rem, min(--composer-clearance,
  100dvh - 4rem - chrome))`, so it sits above the composer however tall it
  wraps, collapsed or expanded. The #1158 anchors (`bottom-40` /
  `md:bottom-54`) stay the floor: the tray only moves up, and routes without
  a composer keep their anchor. The cap keeps the tray's top edge at or below
  4rem, under the 56px (`h-14`) chat header: `chrome` is 5rem for the
  expanded tray's header and Hide rows and 2.5rem for the collapsed pill.
- On /documents (768px and wider, where the table renders) the documents
  table publishes its top edge the same way, as `--documents-clearance`
  (viewport bottom to the table card's top, +8px; removed on unmount and
  while the card is hidden below 768px). The tray anchors at the larger of
  the two clearances under the same floor and cap, so it sits above the
  table. The #1158 `md:bottom-54` anchor was measured at 1024x768-1440x900
  in the All Vaults layout only. With a vault selected the upload dropzone drops its "Select
  a vault to upload documents" notice, which lifts the table 52px (the folder
  tree also moves it right, under the tray's column), and at 1440x900 the expanded tray (bottom edge 684px)
  overlapped the table from its 648.5px top, Actions header included; this
  also happened on master whenever a vault was selected. Now, with a vault
  selected at 1440x900, the tray spans 288-639px. On a tall desktop
  (1920x1080) the old anchor (513-864px) also covered the table and the
  first row's Download/Delete buttons in both layouts, on master too; the
  tray now spans 288-639px with a vault and 340-691px with All Vaults. At
  1024x768 and 1280x800, and with All Vaults up to 1440x900, the table sits
  below the floor anchor and nothing changes. The bulk "Delete Selected"
  toolbar button, which sits just above the table card, can still be under
  the expanded tray at 1440x900 with a vault selected, as on master. The table's top is measured in unscrolled page
  coordinates, so scrolling the page does not move the tray (scrolled content
  can still pass under it, as on master); content appearing above the table
  (stats, the upload queue, banners) re-publishes it.
- Below 1024px, while the evidence sheet is open (at its 45vh peek or its
  85vh full height), the tray stays behind the sheet, as before this change:
  it ignores both clearances and keeps its `bottom-40` /
  `md:bottom-54` anchor under the sheet (the sheet is `z-50`, the tray
  `z-40`). The expanded job list is capped there so the whole panel stays
  below the 45vh peek's top edge (before this change a tray with several
  rows poked out above the peek sheet into the chat column). The tray keeps
  the user's collapsed or expanded state, writes nothing to storage, and
  reappears in place when the sheet closes. The chat header controls and the
  composer stay uncovered at both snaps.
- The composer also re-publishes the clearance when it moves without
  resizing (the below-lg evidence sheet pads the chat column), and on every
  frame after mount until its position has held still (max 2s), so the
  route-entry animation cannot leave a stale value.
- The expanded job list keeps its 18rem cap and never grows past the space
  between the chat header (4rem) and the anchor, less the tray's 5rem of
  header and Hide rows, so the whole panel fits between the chat header and
  the composer: the header's vault selector, Share and Export controls stay
  uncovered. The 4rem header allowance applies only where the composer
  publishes a clearance (/chat). On short viewports the list shrinks so the
  panel stays on screen and scrolls; for example, at 1280x360 off /chat it
  is about 64px tall where master gave it 288px and pushed the panel's top
  off screen. The list is keyboard-focusable whenever it has rows, so its
  hidden rows stay reachable even when none of them has a button (kms and
  reindex rows never do).
  Residual cases:
  - On a viewport so short that the floor itself (10rem / 13.5rem) plus the
    tray header exceeds the height (below roughly 240px / 300px tall), the
    floor wins, as before this change.
  - At 320x568 on /chat the composer card alone (about 311px even when
    empty) leaves no room, so the expanded tray shows its header and Hide
    rows with a zero-height job list, with or without a draft. The same
    happens on /chat at 1280x360. Master showed the rows there but covered
    the composer and its Send button.
  - When the composer is so tall that even the collapsed pill cannot fit
    between the chat header and the composer card (for example a 20-line
    draft at 320x568, where the card's top edge reaches about 69px), the
    tray stays just below the header and sits over the top of the composer
    card: the pill at about 66-104px (35px over the card), the expanded
    tray at about 65-144px (75px over the card, its job list at zero
    height). This
    matches master, where the tray also sat over the card in this state, at
    its fixed anchor (370-408px collapsed, 57-408px expanded with five
    jobs). The header
    controls stay uncovered.
- Below 768px the tray starts collapsed when no preference is stored. A
  stored `activity-tray-collapsed` value (`"true"` / `"false"`) still wins.
- The tray now writes `activity-tray-collapsed` only when the user collapses
  it (Hide) or expands it (the Activity header), never on mount. Visiting the
  app therefore no longer freezes the viewport default into storage: a phone
  visit does not make later desktop visits start collapsed, and a browser
  that has never toggled the tray gets the default for its current width.
  Earlier versions wrote the key on every mount, so most returning browsers
  hold a value nobody chose. The tray therefore runs a one-time reset: the
  first time it mounts in a browser without the `activity-tray-pref-version`
  marker, it discards any stored `activity-tray-collapsed` value and writes
  the marker (`"2"`). Returning users get the default for their width until
  they toggle the tray; from then on a value saved by a click (Hide or the
  Activity header) wins and is never reset again. A header click on an
  already-expanded tray changes nothing and writes nothing.

## Chat panes and rows (U-04, U-05, U-06)

- Opening the evidence (details) pane at 1024-1599px wide auto-collapses the
  session rail; closing the pane restores it unless the user toggled, opened
  or closed the rail in between. At 1600px and wider, and below 1024px,
  nothing changes. No pane width constant changed.
- The non-virtualized Sources list now scrolls in a plain container (like the
  virtualized branch), so long filenames ellipsize inside the pane instead of
  widening every card past its edge. Filenames carry a `title` tooltip.
- Session rows truncate long titles with an ellipsis and keep the More
  options button inside the rail. The 40-character title cap is unchanged;
  the full title is in the `title` tooltip.

## Header, navigation and vault surfaces (U-07 to U-10)

- The header vault menu sizes to its content between 14rem and 24rem
  (bounded by the viewport), so typical vault names are not cut; longer names
  still truncate and carry a `title` tooltip.
- `PageTitleHeader` groups a leading `before` control with the title chip
  (`[data-slot="page-title-before"]`), so the leading control sits beside
  the title whenever both fit on one line; when they do not (a wide "back"
  control on a phone), the group wraps and the title drops to its own line
  at full width instead of being squeezed. Headers without `before` render
  unchanged.
- Settings and Profile moved from the scrolling nav list into the nav footer
  (a labelled "Account" group above Theme / Log out; a 2x2 grid when the nav
  is expanded, one column when it is collapsed), so they are visible without
  scrolling at 1280x800 and 1440x900.
- Vault card icons keep their 20px size beside a wrapping vault name.

## Tests and CI

- New Playwright spec `frontend/e2e/ui-layout.geometry.spec.ts` (seventeen
  legs at 375x667, 390x844, 800x900, 1024x768, 1280x360, 1280x800, 1440x900
  and 1920x1080, one of them an axe check on a scrolling job list, one the
  expanded tray against the documents table and its first row's actions with
  a vault selected and with All Vaults; the 1024x768 / 1440x900 composer leg
  measures both the expanded tray and the collapsed pill),
  appended to the CI "Run e2e smoke suite" list.
- New Vitest specs `ActivityTray.mobileDefault.test.tsx`,
  `DocumentTable.clearance.test.tsx`, `usePublishedClearance.test.tsx` and
  `useChatShellStore.railAutoCollapse.test.ts`; `ChatShell.test.tsx` pins the
  open-evidence-sheet flag.
- The e2e stub gains additive fixtures: `POST /api/chat/sessions` honours a
  string `title`, a `LONGSRC` marker streams a second long-filename source,
  and `POST /_e2e/reset-fixtures` drops the vaults and sessions a spec created
  with `e2e_fixture: true`. The default exchange is unchanged.

## Rollback

Revert the test-only follow-up #1262 first, then this PR's (#1261)
squash-merge commit: #1262 edits this note and `ui-layout.geometry.spec.ts`,
which #1261 adds, so reverting #1261 alone conflicts. The change is frontend
layout plus test fixtures only: no API, migration or settings change. After a
rollback the older build writes `activity-tray-collapsed` on every mount
again, and the `activity-tray-pref-version` marker stays in storage, so
re-applying this change does not repeat the one-time reset for those
browsers. To run the reset again, bump `PREF_VERSION` in
`frontend/src/components/layout/ActivityTray.tsx` (for example to `"3"`).
