import { expect, test } from "@playwright/test";

// Supplemental real-browser geometry coverage for #779. This belongs in the
// existing smoke project so it uses the same stub backend and production
// preview contract as the issue #573 smoke suite. Keep the frozen #778 a11y
// matrix file unchanged.
test.describe("settings status badges at narrow width (#779)", () => {
  test("wrap without clipping any actual badge at either edge", async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 800 });
    await page.goto("/login");
    await page.fill("#login-username", "e2e-user");
    await page.fill("#login-password", "e2e-pass");
    await page.getByRole("button", { name: /sign in/i }).click();
    await page.waitForURL(/\/documents(?:$|[?#])/);
    await page.goto("/settings");

    const badgeLabels = ["Backend", "Embeddings", "Chat"] as const;
    // AMEND (issue #1255): badge locators are scoped to the Overview
    // "Service health" card — the header actions health block is gone (one
    // health surface). The 320px in-viewport and multi-row wrap assertions
    // below are unchanged. A page-wide uniqueness count follows so a
    // duplicate outside the card still fails this check (feedback F-010).
    const serviceHealthCard = page.getByRole("heading", { name: "Service health" })
      .locator("xpath=ancestor::div[.//span[contains(@class,'inline-flex')]][1]");
    const badgeLocator = (label: string) =>
      serviceHealthCard.locator("span.inline-flex").filter({ hasText: new RegExp(`^\\s*${label}\\s*$`) });
    const cardBadges = serviceHealthCard.locator("span.inline-flex").filter({
      hasText: /^(Backend|Embeddings|Chat)$/,
    });
    const row = badgeLocator("Backend").locator("..");
    await expect(serviceHealthCard).toBeVisible();
    await expect(cardBadges).toHaveCount(3);
    for (const label of badgeLabels) {
      await expect(
        page
          .locator("span.inline-flex")
          .filter({ hasText: new RegExp(`^\\s*${label}\\s*$`) }),
      ).toHaveCount(1);
    }
    await expect(row).toBeVisible();
    const bounds = await row.boundingBox();
    expect(bounds).not.toBeNull();
    const viewport = page.viewportSize();
    expect(viewport).not.toBeNull();
    expect(bounds!.x).toBeGreaterThanOrEqual(0);
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(viewport!.width);

    const badgeYPositions = new Set<number>();
    for (const label of badgeLabels) {
      const badge = badgeLocator(label);
      await expect(badge).toHaveCount(1);
      await expect(badge).toBeVisible();
      const badgeBounds = await badge.boundingBox();
      expect(badgeBounds).not.toBeNull();
      expect(badgeBounds!.x).toBeGreaterThanOrEqual(0);
      expect(badgeBounds!.x + badgeBounds!.width).toBeLessThanOrEqual(viewport!.width);
      badgeYPositions.add(Math.round(badgeBounds!.y));
    }

    expect(badgeYPositions.size).toBeGreaterThan(1);
  });
});
