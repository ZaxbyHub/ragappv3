// frontend/e2e/command-palette-close.geometry.spec.ts — issue #1254 (U-16).
//
// The command palette's header is entirely sr-only, so its search input is
// the first visual row, while the shared DialogContent pins its Close button
// at right-4 top-4 with p-2 (a 32px box 16-48px from the content's top-right
// corner). Before the fix that box sat on the input's top-right corner. The
// palette input now reserves the band with mr-10; DialogContent's shared
// styles are unchanged.
//
// Geometry cannot be measured in jsdom, hence this browser spec. Helper
// style (login, strict open-rectangle overlap, requireBox) copied from
// activity-tray.audit1115.geometry.spec.ts / ui-layout.geometry.spec.ts.

import { test, expect, type Locator, type Page } from "@playwright/test";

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
  await expect(page.locator("#main-content")).toBeVisible({ timeout: 20_000 });
}

const VIEWPORTS = [
  { width: 1440, height: 900 },
  { width: 390, height: 844 },
] as const;

test("search and the cold command palette show one safe highlight and open the exact result", async ({ page }) => {
  await page.route("**/api/search/unified?**", (route) =>
    route.fulfill({
      json: {
        results: [{
          type: "document",
          id: 1,
          title: "Coolant manual",
          snippet: "Recircu<mark>lation</mark> interval <mark>note</mark>",
          snippet_segments: [
            { text: "Recircu", highlighted: false },
            { text: "lation", highlighted: true },
            { text: " interval <mark>note</mark>", highlighted: false },
          ],
          vault_id: 1,
          url_hint: "/documents/1",
          score: 1,
        }, {
          type: "document",
          id: 2,
          title: "Coolant manual",
          snippet: "Different edition",
          vault_id: 1,
          url_hint: "/documents/2",
          score: 0.5,
        }],
      },
    }),
  );
  await login(page);
  await page.goto("/search?q=coolant");
  const pageHighlight = page.locator("mark").filter({ hasText: "lation" });
  await expect(pageHighlight).toHaveCount(1);
  await expect(page.locator("mark")).toHaveCount(1);
  await expect(pageHighlight.locator("..")).toHaveText("Recirculation interval <mark>note</mark>");
  await expect(page.locator("em")).toHaveCount(0);

  await page.locator("body").press("Control+k");
  const dialog = page.getByRole("dialog", { name: "Command palette" });
  const input = dialog.getByRole("textbox", { name: "Search commands" });
  await expect(input).toBeFocused();
  await page.keyboard.type("coolant");
  const result = dialog.getByRole("button", { name: /Coolant manual/i })
    .filter({ hasText: "Recirculation interval" });
  await expect(result.locator("mark")).toHaveCount(1);
  await expect(result.locator("mark")).toHaveText("lation");
  await expect(result.locator("mark").locator("..")).toHaveText("Recirculation interval <mark>note</mark>");
  await expect(result.locator("em")).toHaveCount(0);
  await page.keyboard.press("Tab");
  await expect(result).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/documents\/1$/);
  await expect(dialog).toBeHidden();
});

test.describe("command palette close button (issue #1254 U-16)", () => {
  for (const viewport of VIEWPORTS) {
    test(`close button does not overlap the search input at ${viewport.width}x${viewport.height}`, async ({
      page,
    }) => {
      await page.setViewportSize(viewport);
      await login(page);

      // Ctrl/Cmd+K opens the palette on every route (issue #1254 Design 7).
      await page.locator("body").press("Control+k");
      const dialog = page.getByRole("dialog", { name: "Command palette" });
      await expect(dialog).toBeVisible({ timeout: 10_000 });

      const input = dialog.getByRole("textbox", { name: "Search commands" });
      const close = dialog.getByRole("button", { name: "Close" });
      await expect(input).toBeVisible();
      await expect(close).toBeVisible();
      // Measure the settled layout: the dialog opens with a zoom/slide
      // animation whose transform skews bounding boxes mid-flight.
      await dialog.evaluate((el) =>
        Promise.all(el.getAnimations({ subtree: true }).map((a) => a.finished))
      );

      const inputBox = await requireBox(input, "palette search input");
      const closeBox = await requireBox(close, "palette close button");
      expect(
        boxesIntersect(inputBox, closeBox),
        `close button ${JSON.stringify(closeBox)} must not overlap the search input ${JSON.stringify(inputBox)}`
      ).toBe(false);
    });
  }
});
