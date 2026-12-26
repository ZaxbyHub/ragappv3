import { expect, test, type Page } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { assertAxeVersion } from "./axe-version-gate.mjs";

const AXE_PATH = path.resolve(__dirname, "../node_modules/axe-core/axe.min.js");
if (!fs.existsSync(AXE_PATH)) {
  throw new Error(`axe-core not found at ${AXE_PATH} - install frontend dependencies before running this spec`);
}
assertAxeVersion({ axePath: AXE_PATH, minimum: "4.14.0" });

type AxeViolation = { id: string; impact: string; html: string };

// These tests exercise the built Meridian shell with the e2e auth stub and
// synthetic General Chat responses. They do not exercise the real service.
const site = process.env.VITE_APP_BASENAME || "";

async function loginMeridian(page: Page) {
  // Use the stub's ordinary login and refresh cookie, with a member identity
  // on both the first login and subsequent session restoration.
  await page.route("**/api/auth/login", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({ response, json: { ...body, user: { ...body.user, role: "member" } } });
  });
  await page.route("**/api/auth/me", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...await response.json(), role: "member" } });
  });
  await page.goto(`${site}/login`);
  await page.locator("#login-username").fill("e2e-user");
  await page.locator("#login-password").fill("e2e-pass");
  await page.getByRole("button", { name: /sign in/i }).click();
  await page.waitForURL((url) => !url.pathname.endsWith("/login"));
}

async function stubEmbeddedChat(page: Page, options: { enabled?: boolean; revoked?: () => boolean } = {}) {
  const thread = { id: "sample", title: "Synthetic conversation", mode: "off", updated_at: 1700000000 };
  await page.route("**/api/general-chat/capabilities*", (route) => route.fulfill({
    json: { enabled: options.enabled !== false, embedded: true, ready: true },
  }));
  await page.route("**/api/general-chat/launch", (route) => route.fulfill({ json: { token: "synthetic-grant", origin: "" } }));
  await page.route("**/api/general/config", (route) => options.revoked?.()
    ? route.fulfill({ status: 401, json: { detail: "revoked" } })
    : route.fulfill({ json: { models: ["e2e-local-model"], web_available: false } }));
  await page.route("**/api/general/threads", (route) => route.fulfill({ json: [thread] }));
  await page.route("**/api/general/threads/sample", (route) => route.fulfill({ json: {
    ...thread,
    messages: [{ role: "assistant", content: 'Synthetic secret <img src=x onerror="window.e2eInjected=1"> ![tracker](https://example.com/tracker.png) [bad](javascript:alert(1))', sources: [], queries: [] }],
    files: [],
  } }));
}

test.describe("embedded General Chat shell", () => {
  for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
    test(`sidebar navigation and history at ${viewport.width}px`, async ({ page }) => {
      await page.setViewportSize(viewport);
      await stubEmbeddedChat(page);
      await loginMeridian(page);
      if (viewport.width < 760) await page.getByRole("button", { name: "More navigation options" }).click();
      const link = page.getByRole(viewport.width < 760 ? "button" : "link", { name: "General Chat", exact: true });
      await link.focus();
      await expect(link).toBeFocused();
      await page.keyboard.press("Enter");
      await expect(page).toHaveURL(/\/general-chat$/);
      await expect(page.getByLabel("Message General Chat")).toBeVisible();
      await page.reload();
      await expect(page.getByLabel("Message General Chat")).toBeVisible();
      await page.goBack();
      await expect(page).not.toHaveURL(/\/general-chat$/);
      await page.goForward();
      await expect(page.getByLabel("Message General Chat")).toBeVisible();
    });
  }

  test("disabled capability reports unavailable on a direct visit", async ({ page }) => {
    await stubEmbeddedChat(page, { enabled: false });
    await loginMeridian(page);
    await page.goto(`${site}/general-chat`);
    await expect(page.getByRole("alert")).toContainText("General Chat is unavailable");
    await expect(page.getByLabel("Message General Chat")).toHaveCount(0);
  });

  test("untrusted transcript stays inert and grant loss clears it", async ({ page }) => {
    let revoked = false;
    await stubEmbeddedChat(page, { revoked: () => revoked });
    await loginMeridian(page);
    await page.goto(`${site}/general-chat`);
    await expect(page.getByText(/Synthetic secret/)).toBeVisible();
    await expect(page.locator(".gc-markdown img")).toHaveCount(0);
    await expect(page.locator('.gc-markdown a[href^="javascript:"]')).toHaveCount(0);
    expect(await page.evaluate(() => (window as unknown as { e2eInjected?: number }).e2eInjected)).toBeUndefined();
    revoked = true;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByRole("heading", { name: "Your General Chat session ended" })).toBeVisible();
    await expect(page.getByText(/Synthetic secret/)).toHaveCount(0);
  });
});

async function prepareGeneralChat(page: Page, width: number, height: number) {
  await page.setViewportSize({ width, height });
  await page.route("**/api/general/config", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ models: ["e2e-local-model"], web_available: true }),
    }),
  );
  await page.route("**/api/general/threads", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: "[]" }),
  );
  await page.goto(`${site}/general.html#token=general-chat-a11y`);
  await expect(page.getByLabel("Message General Chat")).toBeVisible();
  await expect(page.getByLabel("Message General Chat")).toBeEnabled();
}

async function runAxe(page: Page): Promise<AxeViolation[]> {
  await page.addScriptTag({ path: AXE_PATH });
  return page.evaluate(async (): Promise<AxeViolation[]> => {
    const win = window as unknown as {
      axe?: {
        run: () => Promise<{
          violations: Array<{
            id: string;
            impact: string | null;
            nodes: Array<{ html: string }>;
          }>;
        }>;
      };
    };
    if (!win.axe) throw new Error("window.axe is missing; axe-core injection failed");
    const results = await win.axe.run();
    return results.violations
      .filter((violation) => violation.impact === "serious" || violation.impact === "critical")
      .map((violation) => ({
        id: violation.id,
        impact: violation.impact ?? "unknown",
        html: violation.nodes.slice(0, 3).map((node) => node.html).join(" | "),
      }));
  });
}

test.describe("General Chat accessibility", () => {
  for (const viewport of [
    { width: 320, height: 568 },
    { width: 1280, height: 800 },
  ]) {
    test(`[${viewport.width}x${viewport.height}] axe, focus, and privacy disclosure`, async ({ page }) => {
      await prepareGeneralChat(page, viewport.width, viewport.height);

      await expect(page.getByText("Web searches may include details from messages and files.")).toBeVisible();
      const violations = await runAxe(page);
      expect(violations.map((violation) => `[${violation.impact}] ${violation.id}: ${violation.html}`).join("; ")).toBe("");

      if (viewport.width <= 760) {
        const sidebar = page.locator(".gc-sidebar");
        await expect(sidebar).toHaveAttribute("aria-hidden", "true");
        expect(await sidebar.evaluate((element) => (element as HTMLElement).inert)).toBe(true);
        await page.keyboard.press("Tab");
        expect(await sidebar.evaluate((element) => element.contains(document.activeElement))).toBe(false);

        const menuButton = page.getByRole("button", { name: "Open conversation list" });
        await menuButton.click();
        await expect(sidebar).toHaveAttribute("aria-hidden", "false");
        expect(await sidebar.evaluate((element) => (element as HTMLElement).inert)).toBe(false);
        const closeButton = sidebar.getByRole("button", { name: "Close conversation list" });
        await expect(closeButton).toBeFocused();
        const openDrawerViolations = await runAxe(page);
        expect(openDrawerViolations.map((violation) => violation.id).join(", ")).toBe("");
        const search = page.getByPlaceholder("Search conversations");
        await search.focus();
        await expect(search).toHaveCSS("outline-style", "solid");
        await expect(search).toHaveCSS("outline-color", "rgb(23, 107, 86)");
        await closeButton.click();
        await expect(menuButton).toBeFocused();
      }
    });
  }
});
