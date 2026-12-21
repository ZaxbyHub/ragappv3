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
  await page.goto("/general.html#token=general-chat-a11y");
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
