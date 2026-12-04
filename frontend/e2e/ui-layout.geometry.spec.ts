// frontend/e2e/ui-layout.geometry.spec.ts — issue #1256 (ui-layout) geometry
// acceptance checks against the REAL built app (vite preview :4173) with the
// stub backend (:9090). Layout cannot be measured in jsdom, so every leg here
// reads bounding boxes / computed styles from Chromium.
//
// Selectors follow the existing e2e specs (roles / aria-labels read from the
// component code):
//   * composer card      the "Message input" textarea's parent  (Composer.tsx)
//   * send button        aria-label="Send message"              (Composer.tsx)
//   * Activity tray      region named "Activity"                (ActivityTray.tsx)
//   * session rail       aside[aria-label="Chat sessions"]      (ChatShell.tsx)
//   * evidence pane      aside[aria-label="Details panel"]      (ChatShell.tsx)
//   * chat column        main:not(#main-content) (chat-width-budget.a07 locator)
//   * leading header     [data-slot="page-title-before"]       (PageTitleHeader.tsx)
//
// Fixtures: the vaults and titled sessions below are created through the
// stub's real POST routes with `e2e_fixture: true`, and POST
// /_e2e/reset-fixtures drops exactly those in afterAll (tray seeds go through
// /_e2e/jobs and /_e2e/reset-jobs, as in activity-tray.audit1115). Legs that
// need the a11y seed (/_e2e/a11y-seed) post it themselves and undo it with
// /_e2e/a11y-reset, so the spec passes alone and in any smoke-list order.
//
// Tray preference: the tray runs a one-time reset of `activity-tray-collapsed`
// on its first mount in a browser (it writes `activity-tray-pref-version`).
// Every leg below stores a preference only after the app has mounted, so
// the marker is already present and the stored value wins.

import { test, expect, type Locator, type Page, type APIRequestContext } from "@playwright/test";
import path from "node:path";

const STUB_PORT = process.env.E2E_STUB_PORT || "9090";
const STUB_ORIGIN = `http://localhost:${STUB_PORT}`;
const AXE_PATH = path.resolve(__dirname, "../node_modules/axe-core/axe.min.js");

const LONG_SESSION_TITLE =
  "Draft onboarding checklist for new field technicians in the northern region";
const TYPICAL_VAULT_NAME = "Engineering Standards Library";
const LONG_VAULT_NAME =
  "Northern Region Field Operations and Maintenance Standards Library";
const LONG_FILENAME =
  "Q3-2026 Fleet Operations Review - FINAL (approved by ops council).docx";

type Box = { x: number; y: number; width: number; height: number };

/** Strict open-rectangle overlap test (touching edges is NOT an overlap). */
function boxesIntersect(a: Box, b: Box): boolean {
  return (
    a.x < b.x + b.width &&
    a.x + a.width > b.x &&
    a.y < b.y + b.height &&
    a.y + a.height > b.y
  );
}

/** A present bounding box or a named failure (never a silent null pass). */
async function requireBox(locator: Locator, label: string): Promise<Box> {
  const box = await locator.boundingBox();
  expect(box, `${label} must expose a bounding box`).not.toBeNull();
  return box as Box;
}

/** Real login form (chat-smoke idiom). Lands on /documents. */
async function login(page: Page) {
  await page.goto("/login");
  await page.fill("#login-username", "e2e-user");
  await page.fill("#login-password", "e2e-pass");
  await page.getByRole("button", { name: /sign in/i }).click();
  // Wait for the POST to land before navigating (goto() aborts the in-flight
  // login request and the refresh cookie never gets set).
  await page.waitForURL((url) => !url.pathname.endsWith("/login"), {
    timeout: 20_000,
  });
  await page.goto("/documents");
  // The app shell's main landmark (the nav rail is hidden below md).
  await expect(page.locator("#main-content")).toBeVisible({ timeout: 20_000 });
}

/**
 * Open `path` on /chat and make "E2E Vault" the active vault — idempotently:
 * the menu is only used when the header vault button does not already name
 * it (#1254 auto-selects a vault on first run).
 */
async function openChatWithVault(page: Page, path = "/chat") {
  await page.goto(path);
  await expect(page.getByLabel("Message input")).toBeVisible({ timeout: 20_000 });
  const active = page.getByRole("button", { name: /e2e vault.*active vault/is });
  if (!(await active.isVisible())) {
    await page
      .getByRole("button", { name: /active vault|all vaults selected/i })
      .first()
      .click();
    await page.getByRole("menuitem", { name: /^e2e vault/i }).click();
  }
  await expect(active).toBeVisible({ timeout: 10_000 });
}

async function resetJobs(request: APIRequestContext) {
  const res = await request.post(`${STUB_ORIGIN}/_e2e/reset-jobs`, { timeout: 10_000 });
  expect(res.ok(), "resetting tray seed state failed").toBeTruthy();
}

/** Five running jobs (one per family), as in activity-tray.audit1115. */
async function seedFiveTrayJobs(request: APIRequestContext) {
  for (const family of ["wiki", "draft-room", "kms", "reindex", "ingest"]) {
    const res = await request.post(`${STUB_ORIGIN}/_e2e/jobs`, {
      data: { family },
      timeout: 10_000,
    });
    expect(res.ok(), `seeding ${family} job failed`).toBeTruthy();
  }
}

/** Create a vault fixture unless one with that name already exists. */
async function ensureVault(request: APIRequestContext, name: string) {
  const list = await request.get(`${STUB_ORIGIN}/api/vaults`);
  expect(list.ok()).toBeTruthy();
  const { vaults } = (await list.json()) as { vaults: Array<{ name: string }> };
  if (vaults.some((v) => v.name === name)) return;
  const res = await request.post(`${STUB_ORIGIN}/api/vaults`, {
    data: { name, e2e_fixture: true },
  });
  expect(res.ok(), `creating vault "${name}" failed`).toBeTruthy();
}

/** Create a session fixture in the E2E vault; returns its id. */
async function createSession(request: APIRequestContext, title?: string): Promise<number> {
  const res = await request.post(`${STUB_ORIGIN}/api/chat/sessions`, {
    data: { vault_id: 1, title, e2e_fixture: true },
  });
  expect(res.ok(), "creating a chat session failed").toBeTruthy();
  return ((await res.json()) as { id: number }).id;
}

/** The Activity tray region. */
async function trayRegion(page: Page): Promise<Locator> {
  const region = page.getByRole("region", { name: /activity/i });
  await expect(region).toBeVisible({ timeout: 20_000 });
  return region;
}

/** Text-overflow facts of an element that should ellipsize. */
async function overflowFacts(locator: Locator) {
  return locator.evaluate((el) => ({
    textOverflow: getComputedStyle(el).textOverflow,
    scrollWidth: el.scrollWidth,
    clientWidth: el.clientWidth,
  }));
}

/** Assert the tray box clears the composer card and Send, top edge on screen. */
async function expectTrayClearsComposer(page: Page, region: Locator, tag: string) {
  const card = page.getByLabel("Message input").locator("..");
  const send = page.getByRole("button", { name: "Send message" });
  // Poll: the anchor follows the composer's measured top edge, so allow the
  // layout to settle (fonts, vault pill) before the verdict.
  await expect
    .poll(
      async () => {
        const trayBox = await requireBox(region, `Activity region @${tag}`);
        const cardBox = await requireBox(card, `composer card @${tag}`);
        const sendBox = await requireBox(send, `Send @${tag}`);
        const verdict = {
          overlapsCard: boxesIntersect(trayBox, cardBox),
          overlapsSend: boxesIntersect(trayBox, sendBox),
          topOnScreen: trayBox.y >= 0,
        };
        console.log(
          `[1256][${tag}] tray=${JSON.stringify(trayBox)} card=${JSON.stringify(cardBox)} send=${JSON.stringify(sendBox)} ${JSON.stringify(verdict)}`,
        );
        return verdict;
      },
      { timeout: 5_000, message: `tray must clear the composer @${tag}` },
    )
    .toEqual({ overlapsCard: false, overlapsSend: false, topOnScreen: true });
}

/** Ask a question and open its S1 citation in the below-lg evidence sheet at
 * its 45vh peek. The chip is activated from the keyboard: an expanded tray
 * can sit over the transcript before the sheet opens. Returns the sheet. */
async function openEvidenceSheetPeek(page: Page, viewportHeight: number): Promise<Locator> {
  const sheet = page.locator('[aria-describedby~="evidence-sources-desc"]');
  await page.getByLabel("Message input").fill("Where is the coolant interval documented?");
  // The new answer's citation chip is remounted twice: when streaming ends,
  // and when the saved turn re-keys its row from the temporary id to the
  // server id. Focus taken on an earlier node drops to <body> (product bug,
  // issue #1264). Wait for the save and take the chip from the saved row, so
  // a single focus+Enter lands on a node that stays and a first activation
  // that fails is not hidden by a retry.
  const saved = page.waitForResponse(
    (r) =>
      r.request().method() === "POST" &&
      /\/api\/chat\/sessions\/\d+\/messages\/batch$/.test(new URL(r.url()).pathname),
    { timeout: 20_000 },
  );
  await page.getByLabel("Message input").press("Enter");
  const { messages } = (await (await saved).json()) as {
    messages: Array<{ id: number; role: string }>;
  };
  const answerId = messages.find((m) => m.role === "assistant")?.id;
  expect(answerId, "the saved turn has an assistant row").toBeDefined();
  const chip = page
    .locator(`[data-message-id="${answerId}"]`)
    .getByRole("button", { name: /Source S1: handbook\.pdf/i })
    .first();
  await expect(chip).toBeVisible({ timeout: 20_000 });
  await chip.focus();
  await expect(chip).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(sheet).toHaveAttribute("data-state", "open", { timeout: 10_000 });
  // The sheet height and the chat column's padding animate.
  await page.waitForTimeout(1_000);
  const sheetBox = await requireBox(sheet, "evidence sheet");
  expect(sheetBox.height, "sheet at its 45vh peek").toBeGreaterThan(viewportHeight * 0.4);
  expect(sheetBox.height, "sheet at its 45vh peek").toBeLessThan(viewportHeight * 0.5);
  return sheet;
}

/** Snap the open evidence sheet to its largest (85vh) point. */
async function expandEvidenceSheet(page: Page, sheet: Locator, viewportHeight: number) {
  await sheet.getByRole("button", { name: "Expand evidence sheet" }).click();
  await page.waitForTimeout(1_000);
  const sheetBox = await requireBox(sheet, "evidence sheet");
  expect(sheetBox.height, "sheet at its largest snap").toBeGreaterThan(viewportHeight * 0.8);
}

/** The chat header's right-hand controls whose centre point lands inside
 * the Activity tray (`document.elementFromPoint`); empty when none is
 * covered. */
async function headerControlsUnderTray(page: Page, tag: string): Promise<string[]> {
  const headerControls: Array<[string, Locator]> = [
    ["Export chat", page.getByRole("button", { name: /^export chat$/i })],
    ["Share conversation", page.getByRole("button", { name: /^share conversation/i })],
    ["vault selector", page.getByRole("button", { name: /e2e vault.*active vault/is })],
  ];
  const blocked: string[] = [];
  for (const [label, control] of headerControls) {
    const box = await requireBox(control, `${label} @${tag}`);
    const underTray = await page.evaluate(
      ([cx, cy]) =>
        !!document.elementFromPoint(cx, cy)?.closest('section[aria-label="Activity"]'),
      [box.x + box.width / 2, box.y + box.height / 2],
    );
    if (underTray) blocked.push(label);
  }
  return blocked;
}

/**
 * The Activity tray sits behind the open evidence sheet: a lower z-index, the
 * topmost element at the tray's centre and at its top edge belongs to the
 * sheet (not the tray), the chat header's right-hand controls are not
 * covered at their centres, and the tray box clears the composer card.
 */
async function expectTrayBehindSheet(page: Page, region: Locator, sheet: Locator, tag: string) {
  await expect
    .poll(
      async () => {
        const sheetHandle = await sheet.elementHandle();
        const stacking = await region.evaluate((tray, sheetEl) => {
          const r = tray.getBoundingClientRect();
          const x = r.x + r.width / 2;
          const topAt = (y: number) => {
            const hit = document.elementFromPoint(x, y);
            return {
              inTray: !!hit && tray.contains(hit),
              inSheet: !!hit && !!sheetEl && (sheetEl as Element).contains(hit),
            };
          };
          return {
            trayZ: Number(getComputedStyle(tray).zIndex),
            sheetZ: sheetEl ? Number(getComputedStyle(sheetEl as Element).zIndex) : NaN,
            centre: topAt(r.y + r.height / 2),
            topEdge: topAt(r.y + 2),
          };
        }, sheetHandle);
        const headerBlocked = await headerControlsUnderTray(page, tag);
        const trayBox = await requireBox(region, `Activity region @${tag}`);
        const cardBox = await requireBox(
          page.getByLabel("Message input").locator(".."),
          `composer card @${tag}`,
        );
        const verdict = {
          trayBelowSheet: stacking.trayZ < stacking.sheetZ,
          centreCoveredBySheet: !stacking.centre.inTray && stacking.centre.inSheet,
          topEdgeCoveredBySheet: !stacking.topEdge.inTray && stacking.topEdge.inSheet,
          headerBlocked,
          overlapsCard: boxesIntersect(trayBox, cardBox),
        };
        console.log(
          `[1256][behind-sheet ${tag}] tray=${JSON.stringify(trayBox)} card=${JSON.stringify(cardBox)} ${JSON.stringify(stacking)} ${JSON.stringify(verdict)}`,
        );
        return verdict;
      },
      { timeout: 5_000, message: `tray must stay behind the evidence sheet @${tag}` },
    )
    .toEqual({
      trayBelowSheet: true,
      centreCoveredBySheet: true,
      topEdgeCoveredBySheet: true,
      headerBlocked: [],
      overlapsCard: false,
    });
}

/**
 * Shared body of the "tray behind the open evidence sheet" legs: with the
 * tray expanded (five rows), open the below-lg sheet at its 45vh peek, then
 * snap it to 85vh; at both snaps the tray stays behind the sheet with its
 * expanded state kept. Escape closes the sheet and the tray is back in place,
 * expanded, with the stored preference unchanged (`storedPref` before and
 * after: null when the tray is expanded by default and was never toggled).
 */
async function expectTrayBehindSheetAtBothSnaps(
  page: Page,
  region: Locator,
  viewportHeight: number,
  tag: string,
  storedPref: string | null,
) {
  const header = region.getByRole("button", { name: /^activity/i });
  await expect(header).toHaveAttribute("aria-expanded", "true");
  expect(
    await page.evaluate(() => localStorage.getItem("activity-tray-collapsed")),
    "stored tray preference before the sheet opens",
  ).toBe(storedPref);
  await expect(region.getByRole("listitem")).toHaveCount(5, { timeout: 20_000 });

  const sheet = await openEvidenceSheetPeek(page, viewportHeight);
  // The user's expanded state is kept (no forced pill), behind the sheet.
  await expect(header).toHaveAttribute("aria-expanded", "true");
  await expectTrayBehindSheet(page, region, sheet, `${tag} sheet 45vh`);
  await expectTrayClearsComposer(page, region, `${tag} sheet 45vh`);

  await expandEvidenceSheet(page, sheet, viewportHeight);
  await expect(header).toHaveAttribute("aria-expanded", "true");
  await expectTrayBehindSheet(page, region, sheet, `${tag} sheet 85vh`);
  await expectTrayClearsComposer(page, region, `${tag} sheet 85vh`);

  await page.keyboard.press("Escape");
  await expect(sheet).toBeHidden({ timeout: 10_000 });
  await expect(region).toBeVisible();
  await expect(header).toHaveAttribute("aria-expanded", "true");
  await expect(region.getByRole("listitem")).toHaveCount(5, { timeout: 20_000 });
  await expectTrayClearsComposer(page, region, `${tag} sheet closed`);
  expect(
    await page.evaluate(() => localStorage.getItem("activity-tray-collapsed")),
    "the sheet never writes the tray preference",
  ).toBe(storedPref);
}

test.describe("ui-layout geometry (issue #1256)", () => {
  test("evidence defaults open at the wide breakpoint and keeps an explicit close", async ({ page }) => {
    await page.setViewportSize({ width: 2559, height: 900 });
    await login(page);
    await openChatWithVault(page);
    await expect(page.getByRole("button", { name: "Show details panel" })).toBeVisible();

    await page.setViewportSize({ width: 2560, height: 900 });
    await page.reload();
    const close = page.getByRole("button", { name: "Hide details panel" });
    await expect(close).toBeVisible();
    const panel = page.getByLabel("Details panel", { exact: true });
    await expect.poll(async () => (await panel.boundingBox())?.width ?? 0).toBeGreaterThan(400);
    await page.getByLabel("Message input").fill("Where is the coolant interval documented?");
    await page.getByLabel("Message input").press("Enter");
    await expect(panel.getByRole("tab", { name: "Preview" })).toHaveAttribute("aria-selected", "true");
    await expect(panel.getByRole("heading", { name: "handbook.pdf" })).toBeVisible();
    await close.click();
    await page.reload();
    await expect(page.getByRole("button", { name: "Show details panel" })).toBeVisible();
  });

  test("one citation activation opens its exact supporting passage in Preview", async ({ page }) => {
    await page.setViewportSize({ width: 800, height: 900 });
    const passage = "The coolant interval is 500 hours.";
    const context = `Maintenance schedule\n${passage}\nRecord the latest service date.`;
    await page.route("**/api/search/chunks/**/context?**", (route) => {
      const path = new URL(route.request().url()).pathname;
      expect(path).toBe("/api/search/chunks/42_default_0/context");
      return route.fulfill({
        json: {
          id: "42_default_0",
          file_id: "42",
          filename: "handbook.pdf",
          chunk_index: 0,
          chunk_text: passage,
          context_text: context,
          context_source: "parent_window",
        },
      });
    });
    await login(page);
    await openChatWithVault(page);
    const sheet = await openEvidenceSheetPeek(page, 900);
    await expect(sheet.getByRole("tab", { name: "Preview" })).toHaveAttribute("aria-selected", "true");
    const preview = sheet.getByRole("tabpanel", { name: "Preview" });
    await expect(preview.getByRole("heading", { name: "handbook.pdf" })).toBeVisible();
    await expect(preview.locator("mark[data-support-span]")).toHaveText(passage);
    await expect(preview.getByText("Maintenance schedule", { exact: false })).toHaveCount(1);
  });

  test.beforeAll(async ({ request }) => {
    await ensureVault(request, TYPICAL_VAULT_NAME);
    await ensureVault(request, LONG_VAULT_NAME);
  });

  test.afterAll(async ({ request }) => {
    const fixtures = await request.post(`${STUB_ORIGIN}/_e2e/reset-fixtures`, { timeout: 10_000 });
    expect(fixtures.ok(), "resetting the e2e_fixture vaults/sessions failed").toBeTruthy();
    await resetJobs(request);
  });

  test("activity tray clears the composer at 390x844", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await login(page);
    await resetJobs(page.request);
    await seedFiveTrayJobs(page.request);
    await openChatWithVault(page);
    await expect(page.getByRole("button", { name: "Send message" })).toBeVisible();

    const region = await trayRegion(page);
    const header = region.getByRole("button", { name: /^activity/i });
    await expect(header).toHaveText(/Activity \(5\)/, { timeout: 20_000 });
    // Default state on a phone with no stored preference: it clears the
    // composer, and it is the collapsed pill.
    await expectTrayClearsComposer(page, region, "390x844 default");
    await expect(header).toHaveAttribute("aria-expanded", "false");

    // Expanded: the header expands it; the panel still clears the composer
    // and its top edge stays on screen.
    await header.click();
    await expect(header).toHaveAttribute("aria-expanded", "true");
    await expect(region.getByRole("listitem")).toHaveCount(5, { timeout: 20_000 });
    await expectTrayClearsComposer(page, region, "390x844 expanded");
  });

  test("activity tray clears the composer card at 1024x768 and 1440x900", async ({ page }) => {
    await login(page);
    for (const viewport of [
      { width: 1024, height: 768 },
      { width: 1440, height: 900 },
    ]) {
      const tag = `${viewport.width}x${viewport.height}`;
      await page.setViewportSize(viewport);
      await resetJobs(page.request);
      await seedFiveTrayJobs(page.request);
      await openChatWithVault(page);

      const region = await trayRegion(page);
      const header = region.getByRole("button", { name: /^activity/i });
      // The header click is expand-only: at 1024 (no stored preference,
      // desktop default expanded) it changes nothing and writes nothing; at
      // 1440 it re-expands the pill the 1024 iteration collapsed.
      await header.click();
      await expect(header).toHaveAttribute("aria-expanded", "true");
      await expect(region.getByRole("listitem")).toHaveCount(5, { timeout: 20_000 });
      await expectTrayClearsComposer(page, region, `${tag} expanded`);

      // Collapsed pill (Hide): it also clears the composer card and Send.
      await region.getByRole("button", { name: /^hide$/i }).click();
      await expect(header).toHaveAttribute("aria-expanded", "false");
      await expect(region.getByRole("listitem")).toHaveCount(0);
      await expectTrayClearsComposer(page, region, `${tag} collapsed`);
    }
  });

  test("composer clearance tracks the composer when the evidence sheet opens at 390x844", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await login(page);
    // Route entry through the client router (PageShell's page transition
    // animates the new route in with a translate), so the "mount" check
    // measures the Composer's own mount path — before any vault switch,
    // which would republish through the ResizeObserver.
    // (The nav rail is hidden at 390, so drive the router with a history
    // push + popstate, which React Router's BrowserRouter listens to.)
    await page.evaluate(() => {
      window.history.pushState({}, "", "/chat");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.getByLabel("Message input")).toBeVisible({ timeout: 20_000 });

    // The Composer publishes innerHeight - top + 8 of its root (the element
    // that holds the vault pill, attachment chips and the card); the card is
    // the textarea's parent and lies inside it.
    const card = page.getByLabel("Message input").locator("..");
    const composerRoot = card.locator("..");
    const facts = async () => {
      const published = await page.evaluate(() =>
        parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--composer-clearance")),
      );
      const rootBox = await requireBox(composerRoot, "composer root");
      const cardBox = await requireBox(card, "composer card");
      const innerHeight = await page.evaluate(() => window.innerHeight);
      return {
        published,
        expected: innerHeight - rootBox.y + 8,
        cardExpected: innerHeight - cardBox.y + 8,
      };
    };
    const tracks = async (tag: string) => {
      await expect
        .poll(
          async () => {
            const f = await facts();
            console.log(`[1256][clearance ${tag}] ${JSON.stringify(f)}`);
            return (
              Math.abs(f.published - f.expected) <= 2 &&
              f.published >= f.cardExpected - 2
            );
          },
          { timeout: 5_000, message: `--composer-clearance must track the composer @${tag}` },
        )
        .toBe(true);
    };
    // Let the route-entry animation settle, then the published value must
    // match the settled composer (no later event is allowed to fix it up).
    await page.waitForTimeout(800);
    const settled = await facts();
    console.log(`[1256][clearance mount] ${JSON.stringify(settled)}`);
    expect(Math.abs(settled.published - settled.expected), "mount-path clearance").toBeLessThanOrEqual(2);

    await openChatWithVault(page, page.url().replace(/^https?:\/\/[^/]+/, ""));
    await tracks("after vault selection");

    await page.getByLabel("Message input").fill("Where is the coolant interval documented?");
    await page.getByLabel("Message input").press("Enter");
    const chip = page.getByRole("button", { name: /Source S1: handbook\.pdf/i }).first();
    await expect(chip).toBeVisible({ timeout: 20_000 });
    await chip.click();
    await expect(page.getByRole("dialog").filter({ hasText: "Evidence" }).first()).toBeVisible({
      timeout: 10_000,
    });
    // The sheet and the chat column's padding animate (~500ms).
    await page.waitForTimeout(1_000);
    await tracks("sheet open");
  });

  test("activity tray stays behind the open evidence sheet at both snaps and reappears expanded at 800x900", async ({ page }) => {
    await page.setViewportSize({ width: 800, height: 900 });
    await login(page);
    await resetJobs(page.request);
    await seedFiveTrayJobs(page.request);
    await openChatWithVault(page);

    const region = await trayRegion(page);
    // Expand-only: already expanded at 800 (no stored preference), so the
    // click writes nothing.
    await region.getByRole("button", { name: /^activity/i }).click();
    await expectTrayBehindSheetAtBothSnaps(page, region, 900, "800x900", null);
  });

  test("activity tray stays behind the open evidence sheet at both snaps and reappears expanded at 390x844", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await login(page);
    await resetJobs(page.request);
    await seedFiveTrayJobs(page.request);
    await openChatWithVault(page);

    const region = await trayRegion(page);
    // Expand first (the phone default is collapsed) so the leg proves the
    // sheet keeps the user's expanded state behind it.
    await region.getByRole("button", { name: /^activity/i }).click(); // expand-only
    await expectTrayBehindSheetAtBothSnaps(page, region, 844, "390x844", "false");
  });

  test("activity tray with a stored expanded preference stays behind the open evidence sheet at 375x667", async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 667 });
    await login(page);
    await resetJobs(page.request);
    await seedFiveTrayJobs(page.request);
    // Pick the vault while the tray is still at its collapsed phone default,
    // then store the expanded preference and reload: the tray mounts
    // expanded from storage, not from a click.
    await openChatWithVault(page);
    await page.evaluate(() => localStorage.setItem("activity-tray-collapsed", "false"));
    await page.reload();
    await expect(page.getByLabel("Message input")).toBeVisible({ timeout: 20_000 });
    await expect(page.getByRole("button", { name: /e2e vault.*active vault/is })).toBeVisible({
      timeout: 10_000,
    });

    const region = await trayRegion(page);
    await expectTrayBehindSheetAtBothSnaps(page, region, 667, "375x667", "false");
  });

  test("expanded activity tray clears the chat header controls and the composer at 375x667", async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 667 });
    await login(page);
    await resetJobs(page.request);
    await seedFiveTrayJobs(page.request);
    // Pick the vault with the tray at its collapsed phone default, then mount
    // it expanded from a stored preference.
    await openChatWithVault(page);
    await page.evaluate(() => localStorage.setItem("activity-tray-collapsed", "false"));
    await page.reload();
    await expect(page.getByLabel("Message input")).toBeVisible({ timeout: 20_000 });
    await expect(page.getByRole("button", { name: /e2e vault.*active vault/is })).toBeVisible({
      timeout: 10_000,
    });

    const region = await trayRegion(page);
    const header = region.getByRole("button", { name: /^activity/i });
    await expect(header).toHaveAttribute("aria-expanded", "true");
    await expect(region.getByRole("listitem")).toHaveCount(5, { timeout: 20_000 });
    // No sheet: the tray rides above the composer, and its list is capped so
    // the whole panel fits below the chat header.
    await expectTrayClearsComposer(page, region, "375x667 expanded no sheet");
    await expect
      .poll(
        async () => {
          const blocked = await headerControlsUnderTray(page, "375x667 expanded no sheet");
          const trayBox = await requireBox(region, "Activity region");
          console.log(
            `[1256][header 375x667] tray=${JSON.stringify(trayBox)} headerBlocked=${JSON.stringify(blocked)}`,
          );
          return blocked;
        },
        { timeout: 5_000, message: "the expanded tray must not cover the chat header controls" },
      )
      .toEqual([]);
  });

  test("a scrolling activity job list without row buttons stays keyboard-focusable at 1280x360", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 360 });
    await login(page);
    await resetJobs(page.request);
    // kms and reindex rows are never cancellable, so the rows carry no
    // buttons; at 360px tall the clamp makes the list scroll.
    for (const family of ["kms", "reindex", "kms", "reindex"]) {
      const res = await page.request.post(`${STUB_ORIGIN}/_e2e/jobs`, {
        data: { family },
        timeout: 10_000,
      });
      expect(res.ok(), `seeding ${family} job failed`).toBeTruthy();
    }
    await page.goto("/documents");
    const region = await trayRegion(page);
    await expect(region.getByRole("button", { name: /^activity/i })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    await expect(region.getByRole("listitem")).toHaveCount(4, { timeout: 20_000 });
    const list = region.getByRole("list", { name: "Background jobs" });
    const dims = await list.evaluate((el) => ({
      client: el.clientHeight,
      scroll: el.scrollHeight,
      buttons: el.querySelectorAll("button").length,
    }));
    console.log(`[1256][tray list 1280x360] ${JSON.stringify(dims)}`);
    expect(dims.buttons, "fixture rows must carry no buttons").toBe(0);
    expect(dims.scroll, "the clamped list must scroll at 1280x360").toBeGreaterThan(dims.client);
    await page.addScriptTag({ path: AXE_PATH });
    // Full default rule set, argument-less (the a11y-gate contract,
    // scripts/check_l07_a11y_gate_wired.py); keep only nodes in the tray.
    const violations = await page.evaluate(async () => {
      const tray = document.querySelector('section[aria-label="Activity"]');
      const res = await (
        window as unknown as {
          axe: {
            run: () => Promise<{
              violations: Array<{ id: string; nodes: Array<{ target: string[] }> }>;
            }>;
          };
        }
      ).axe.run();
      return res.violations
        .filter((v) =>
          v.nodes.some((n) => {
            const el = document.querySelector(n.target[n.target.length - 1]);
            return el !== null && tray !== null && tray.contains(el);
          }),
        )
        .map((v) => v.id);
    });
    expect(violations).toEqual([]);
  });

  test("expanded activity tray clears the documents table and its first row's actions, with a vault and with All Vaults", async ({ page }) => {
    await login(page);
    // Self-seeded (k06 idiom): the a11y seed's folders and the other
    // seed-gated rows are part of the measured layout, so the leg no longer
    // depends on k06/k07/k08 having left the seed behind. Its document row
    // is dropped by the first resetJobs below, exactly as when those specs
    // ran first. Undone (with the running tray jobs) in `finally`, so later
    // legs see neither.
    const seeded = await page.request.post(`${STUB_ORIGIN}/_e2e/a11y-seed`, { data: {} });
    expect(seeded.ok(), "stub control /_e2e/a11y-seed failed").toBeTruthy();
    try {
      // A selected vault adds the folder tree beside the table and moves the
      // table up and left (#1254 auto-selects a vault on first run); All
      // Vaults is the layout the audit1115 spec measured.
      for (const vault of ["1", "all"]) {
        for (const viewport of [
          { width: 1024, height: 768 },
          { width: 1280, height: 800 },
          { width: 1440, height: 900 },
          // Tall desktop: the #1158 anchor covered the first row's actions here
          // in both layouts.
          { width: 1920, height: 1080 },
        ]) {
          const tag = `vault=${vault} ${viewport.width}x${viewport.height}`;
          await page.setViewportSize(viewport);
          await page.evaluate((id) => localStorage.setItem("kv_active_vault_id", id), vault);
          await resetJobs(page.request);
          // The ingest seed materializes a documents-table row.
          await seedFiveTrayJobs(page.request);
          await page.goto("/documents");

          const table = page.locator("table").first();
          await expect(table).toBeVisible({ timeout: 20_000 });
          const firstRow = table.locator("tbody tr").first();
          const actions = firstRow.getByRole("button", {
            name: /^(download|delete) document$/i,
          });
          await expect(actions.first()).toBeVisible({ timeout: 20_000 });
          const region = await trayRegion(page);
          const header = region.getByRole("button", { name: /^activity/i });
          await expect(header).toHaveAttribute("aria-expanded", "true");
          await expect(region.getByRole("listitem")).toHaveCount(5, { timeout: 20_000 });

          // Poll: the anchor follows the table's measured top edge, so let the
          // page transition and late-loading content above the table settle.
          await expect
            .poll(
              async () =>
                boxesIntersect(
                  await requireBox(region, `Activity tray @${tag}`),
                  await requireBox(table, `documents table @${tag}`),
                ),
              { timeout: 5_000, message: `tray must not overlap the documents table @${tag}` },
            )
            .toBe(false);

          // The first row's action buttons: hit-test their centre, so a tray
          // painted over them (z-40, fixed) fails even when the boxes are
          // measured from the wrong element.
          const count = await actions.count();
          const boxes: Box[] = [];
          for (let i = 0; i < count; i += 1) {
            boxes.push(await requireBox(actions.nth(i), `first-row action ${i} @${tag}`));
          }
          const left = Math.min(...boxes.map((b) => b.x));
          const right = Math.max(...boxes.map((b) => b.x + b.width));
          const top = Math.min(...boxes.map((b) => b.y));
          const bottom = Math.max(...boxes.map((b) => b.y + b.height));
          const centre = { x: (left + right) / 2, y: (top + bottom) / 2 };
          const trayBox = await requireBox(region, `Activity tray @${tag}`);
          const tableBox = await requireBox(table, `documents table @${tag}`);
          console.log(
            `[1256][documents ${tag}] tray=${JSON.stringify(trayBox)} table=${JSON.stringify(tableBox)} actions=${JSON.stringify({ left, top, right, bottom })}`,
          );
          const hitInTray = await page.evaluate(({ x, y }) => {
            const hit = document.elementFromPoint(x, y);
            return hit !== null && hit.closest('[aria-label="Activity"]') !== null;
          }, centre);
          expect(hitInTray, `the first row's actions must not be under the tray @${tag}`).toBe(
            false,
          );
          // The tray's top edge stays on screen.
          expect.soft(trayBox.y, `tray top edge @${tag}`).toBeGreaterThanOrEqual(0);
        }
      }
    } finally {
      const unseeded = await page.request.post(`${STUB_ORIGIN}/_e2e/a11y-reset`, { data: {} });
      expect(unseeded.ok(), "stub control /_e2e/a11y-reset failed").toBeTruthy();
      await resetJobs(page.request);
    }
  });

  test("a leading header control never squeezes the title at 390x844", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await login(page);
    // /draft-room/1 is served by the stub's a11y seed ("A11Y Fixture Draft");
    // its header passes a ~137px "back" control as `before`.
    await page.request.post(`${STUB_ORIGIN}/_e2e/a11y-seed`, { data: {} });
    try {
      await page.goto("/draft-room/1");
      const heading = page.getByRole("heading", { level: 1, name: "A11Y Fixture Draft" });
      await expect(heading).toBeVisible({ timeout: 20_000 });
      await expect(page.locator('[data-slot="page-title-before"]').first()).toBeVisible();
      await page.waitForTimeout(400);
      const facts = await heading.evaluate((el) => {
        const rect = el.getBoundingClientRect();
        const lineHeight = parseFloat(getComputedStyle(el).lineHeight);
        return { width: rect.width, height: rect.height, lineHeight, lines: rect.height / lineHeight };
      });
      console.log(`[1256][draft header 390] ${JSON.stringify(facts)}`);
      expect.soft(facts.lines, "h1 line count").toBeLessThanOrEqual(2.1);
      expect(facts.width, "h1 width").toBeGreaterThanOrEqual(200);
    } finally {
      await page.request.post(`${STUB_ORIGIN}/_e2e/a11y-reset`, { data: {} });
    }
  });

  test("source cards fit the evidence pane and ellipsize long filenames", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await login(page);
    const sessionId = await createSession(page.request);
    await openChatWithVault(page, `/chat/${sessionId}`);

    const composer = page.getByLabel("Message input");
    await composer.fill("LONGSRC: summarize the fleet operations review");
    await composer.press("Enter");
    await expect(
      page.getByRole("button", { name: /Source S1: handbook\.pdf/i }).first(),
    ).toBeVisible({ timeout: 20_000 });

    await page.getByRole("button", { name: "Show details panel" }).click();
    const pane = page.locator('aside[aria-label="Details panel"]');
    const list = pane.getByRole("list", { name: "Sources list" });
    const items = list.getByRole("listitem");
    await expect(items).toHaveCount(2, { timeout: 10_000 });
    // The pane animates its width open (300ms transition).
    await expect
      .poll(async () => (await requireBox(pane, "Details panel")).width, { timeout: 5_000 })
      .toBeGreaterThanOrEqual(399);
    await page.waitForTimeout(400);

    const paneBox = await requireBox(pane, "Details panel");
    const paneRight = paneBox.x + paneBox.width;
    for (let i = 0; i < 2; i += 1) {
      const itemBox = await requireBox(items.nth(i), `Sources list item ${i}`);
      console.log(
        `[1256][sources] pane=${JSON.stringify(paneBox)} item${i}=${JSON.stringify(itemBox)}`,
      );
      expect
        .soft(itemBox.x + itemBox.width, `Sources list item ${i} right edge`)
        .toBeLessThanOrEqual(paneRight + 0.5);
    }

    const filename = list.getByText(LONG_FILENAME, { exact: true });
    await expect(filename).toBeVisible();
    const facts = await overflowFacts(filename);
    console.log(`[1256][sources] filename=${JSON.stringify(facts)}`);
    expect(facts.textOverflow).toBe("ellipsis");
    expect(facts.scrollWidth).toBeGreaterThan(facts.clientWidth);
  });

  test("transcript keeps at least 640px with the evidence pane open at 1440x900", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await login(page);
    await openChatWithVault(page);

    const rail = page.locator('aside[aria-label="Chat sessions"]');
    // Default at 1440: the session rail is open.
    await expect
      .poll(async () => (await requireBox(rail, "Chat sessions rail")).width, { timeout: 5_000 })
      .toBeGreaterThan(0);

    await page.getByRole("button", { name: "Show details panel" }).click();
    await expect(page.getByRole("button", { name: "Hide details panel" })).toBeVisible();

    const chatColumn = page.locator("main:not(#main-content)");
    // Rail and pane animate their widths (300ms); poll the settled layout.
    // Collapsed: no content width left (clientWidth excludes the aside's
    // 1px `md:border-r`, which is all its bounding box keeps).
    await expect
      .poll(async () => rail.evaluate((el) => el.clientWidth), { timeout: 5_000 })
      .toBe(0);
    expect((await requireBox(rail, "Chat sessions rail")).width).toBeLessThanOrEqual(1);
    await expect
      .poll(async () => (await requireBox(chatColumn, "chat column")).width, { timeout: 5_000 })
      .toBeGreaterThanOrEqual(640);
  });

  test("a long session title ellipsizes and keeps its More options button inside the rail", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await login(page);
    await createSession(page.request, LONG_SESSION_TITLE);
    await openChatWithVault(page);

    const rail = page.locator('aside[aria-label="Chat sessions"]');
    const titleName = `Chat session: ${LONG_SESSION_TITLE}`;
    const titleButton = rail.getByRole("button", { name: titleName });
    await expect(titleButton.first()).toBeVisible({ timeout: 20_000 });
    // `has` is queried relative to each listitem, so it is root-less.
    const row = rail
      .getByRole("listitem")
      .filter({ has: page.getByRole("button", { name: titleName }) })
      .first();
    const more = row.getByRole("button", { name: "More options" });
    await expect(more).toBeAttached();
    await page.waitForTimeout(400); // rail width transition

    const railBox = await requireBox(rail, "Chat sessions rail");
    const moreBox = await requireBox(more, "More options");
    console.log(`[1256][session] rail=${JSON.stringify(railBox)} more=${JSON.stringify(moreBox)}`);
    expect.soft(moreBox.x, "More options left edge").toBeGreaterThanOrEqual(railBox.x);
    expect.soft(moreBox.y, "More options top edge").toBeGreaterThanOrEqual(railBox.y);
    expect
      .soft(moreBox.x + moreBox.width, "More options right edge")
      .toBeLessThanOrEqual(railBox.x + railBox.width);
    expect
      .soft(moreBox.y + moreBox.height, "More options bottom edge")
      .toBeLessThanOrEqual(railBox.y + railBox.height);

    const titleSpan = titleButton.first().locator("span").first();
    const facts = await overflowFacts(titleSpan);
    console.log(`[1256][session] title=${JSON.stringify(facts)}`);
    expect(facts.textOverflow).toBe("ellipsis");
    expect(facts.scrollWidth).toBeGreaterThan(facts.clientWidth);
  });

  test("vault menu shows a typical vault name without truncation", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await login(page);
    await openChatWithVault(page);

    await page.getByRole("button", { name: /e2e vault.*active vault/is }).click();
    const menu = page.getByRole("menu");
    await expect(menu).toBeVisible();
    const name = menu.getByText(TYPICAL_VAULT_NAME, { exact: true });
    await expect(name).toBeVisible();
    // Radix animates the menu in (zoom-in-95); measure the settled box.
    await page.waitForTimeout(300);

    const facts = await overflowFacts(name);
    const menuBox = await requireBox(menu, "vault menu content");
    console.log(`[1256][vault-menu] menu=${JSON.stringify(menuBox)} name=${JSON.stringify(facts)}`);
    expect(facts.scrollWidth).toBeLessThanOrEqual(facts.clientWidth);
    expect(menuBox.width).toBeGreaterThanOrEqual(224);
    expect(menuBox.width).toBeLessThanOrEqual(384);
  });

  test("page header keeps the leading icon beside the title", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await login(page);
    await page.goto("/review-queue");

    const heading = page.getByRole("heading", { level: 1 }).first();
    await expect(heading).toBeVisible({ timeout: 20_000 });
    const before = page.locator('[data-slot="page-title-before"]').first();
    await expect(before).toBeVisible();
    const chip = heading.locator("..");

    const beforeBox = await requireBox(before, "page-title-before");
    const chipBox = await requireBox(chip, "title chip");
    const gap = chipBox.x - (beforeBox.x + beforeBox.width);
    console.log(`[1256][header] before=${JSON.stringify(beforeBox)} chip=${JSON.stringify(chipBox)} gap=${gap}`);
    // Signed: beside the chip (no overlap) and within 16px of it.
    expect(gap, "leading control must not overlap the title chip").toBeGreaterThanOrEqual(0);
    expect(gap, "leading control within 16px of the title chip").toBeLessThanOrEqual(16);
  });

  test("Settings and Profile are visible without scrolling the nav", async ({ page }) => {
    await login(page);
    for (const viewport of [
      { width: 1280, height: 800 },
      { width: 1440, height: 900 },
    ]) {
      const tag = `${viewport.width}x${viewport.height}`;
      await page.setViewportSize(viewport);
      await page.goto("/documents");
      const nav = page.getByRole("navigation", { name: "Main navigation" });
      await expect(nav).toBeVisible({ timeout: 20_000 });
      // The stub user is superadmin, so every admin item renders above.
      await expect(nav.getByRole("link", { name: "Organizations" })).toBeAttached();
      await expect(nav.getByRole("button", { name: "Collapse sidebar" })).toBeVisible();
      await page.waitForTimeout(400); // nav width transition

      for (const label of ["Settings", "Profile"]) {
        const link = nav.getByRole("link", { name: label, exact: true });
        await expect(link, `${label} @${tag}`).toBeInViewport({ ratio: 1 });
        const hit = await link.evaluate((el) => {
          const rect = el.getBoundingClientRect();
          const top = document.elementFromPoint(
            rect.left + rect.width / 2,
            rect.top + rect.height / 2,
          );
          return top !== null && (top === el || el.contains(top));
        });
        expect.soft(hit, `${label} must be the topmost element at its centre @${tag}`).toBe(true);
      }
    }
  });

  test("vault card icon keeps its size beside a two-line name", async ({ page }) => {
    await page.setViewportSize({ width: 1024, height: 768 });
    await login(page);
    await page.goto("/vaults");

    const title = page.getByRole("heading", { name: LONG_VAULT_NAME, exact: true });
    await expect(title).toBeVisible({ timeout: 20_000 });
    const titleBox = await requireBox(title, "long vault card title");
    const lineHeight = await title.evaluate((el) => parseFloat(getComputedStyle(el).lineHeight));
    // Precondition: the name really wraps at this width.
    expect(titleBox.height, "the long vault name must wrap").toBeGreaterThan(lineHeight * 1.5);

    const icon = title.locator("xpath=preceding-sibling::*[1]");
    const iconBox = await requireBox(icon, "vault card icon");
    console.log(`[1256][vault-card] title=${JSON.stringify(titleBox)} icon=${JSON.stringify(iconBox)}`);
    expect(iconBox.width).toBeCloseTo(20, 0);
  });
});
