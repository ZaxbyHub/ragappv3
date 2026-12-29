// frontend/e2e/chat-smoke.spec.ts — issue #573 (AC7) acceptance check C7.
//
// Four e2e smoke tests against the REAL built app (vite preview :4173) with
// the stub backend (:9090). Selectors are resilient (aria-labels / roles /
// ids read from the component code — no brittle CSS):
//   * composer textarea  aria-label="Message input"      (Composer.tsx)
//   * stop button        aria-label="Stop generating"    (Composer.tsx)
//   * interrupted banner [data-interrupted-status]       (TranscriptPane.tsx)
//   * citation chip      aria-label "Source S1: handbook.pdf" (SourceCitation.tsx)
//   * evidence pane      aside[aria-label="Details panel"]   (ChatShell.tsx)
//   * login form         #login-username / #login-password   (LoginPage.tsx)

import { test, expect, type Page } from "@playwright/test";

async function login(page: Page) {
  await page.goto("/login");
  await page.fill("#login-username", "e2e-user");
  await page.fill("#login-password", "e2e-pass");
  await page.getByRole("button", { name: /sign in/i }).click();
  // Wait for the POST to land before navigating. goto() tears down the
  // document and aborts the in-flight login request, so the httpOnly refresh
  // cookie never gets set and /chat boots anonymous — redirecting straight back
  // to an empty /login. Same discipline as the waitForURL-based helpers.
  await page.waitForURL((url) => !url.pathname.endsWith("/login"), {
    timeout: 20_000,
  });
  // "/" redirects to /documents — go to the chat surface explicitly.
  await page.goto("/chat");
  await expect(page.getByLabel("Message input")).toBeVisible({ timeout: 20_000 });
  // The composer refuses to send without an active vault ("Please select a
  // vault before starting a chat") — make the stub's concrete vault active so
  // the send path is live.
  // AMEND (issue #1254, Design 12): idempotent — a first-run context now
  // auto-selects the first vault with documents (the stub's E2E Vault), so the
  // menu is only used when the header does not already name it.
  // Review F-007 (PR #1263): wait for EITHER settled trigger state (a timeout
  // or any other error fails setup loudly), and click whichever trigger is
  // present at click time, so an auto-select landing mid-helper cannot strand
  // the click on a vanished "All vaults" button. Re-selecting E2E Vault is
  // harmless, so the helper stays idempotent.
  const active = page.getByRole("button", { name: /e2e vault.*active vault/is }).first();
  const allVaults = page
    .getByRole("button", { name: /all vaults.*all vaults selected/is })
    .first();
  await active.or(allVaults).first().waitFor({ state: "visible", timeout: 20_000 });
  if (!(await active.isVisible())) {
    await active.or(allVaults).first().click();
    await page.getByRole("menuitem", { name: /e2e vault/i }).click();
  }
  await expect(active).toBeVisible({ timeout: 10_000 });
}

async function sendQuestion(page: Page, question: string) {
  const composer = page.getByLabel("Message input");
  await composer.fill(question);
  await composer.press("Enter");
}

/** Find the stub session whose user row contains `needle` (newest wins). */
async function findSessionIdByUserContent(page: Page, needle: string): Promise<number | null> {
  const listRes = await page.request.get("/api/chat/sessions");
  if (!listRes.ok()) return null;
  const { sessions } = (await listRes.json()) as { sessions?: Array<{ id: number }> };
  for (const s of sessions ?? []) {
    const detailRes = await page.request.get(`/api/chat/sessions/${s.id}`);
    if (!detailRes.ok()) continue;
    const detail = (await detailRes.json()) as {
      messages?: Array<{ role: string; content: string; status?: string }>;
    };
    const found = (detail.messages ?? []).some(
      (m) => m.role === "user" && m.content.includes(needle)
    );
    if (found) return s.id;
  }
  return null;
}

test.describe("chat smoke (issue #573 AC7 / C7)", () => {
  test("send: submitting a question streams an assistant answer", async ({ page }) => {
    await login(page);

    await sendQuestion(page, "What did the maintenance manual say about coolant?");

    // The user turn is rendered...
    await expect(
      page.getByText("What did the maintenance manual say about coolant?")
    ).toBeVisible({ timeout: 10_000 });
    // ...the assistant answer streams in...
    await expect(page
      .getByRole("log", { name: "Chat messages" })
      .getByRole("article")
      .filter({ hasText: /Here is the streamed answer/i })).toBeVisible({
      timeout: 20_000,
    });
    // ...and the final sources from the done frame render a citation chip.
    await expect(
      page.getByRole("button", { name: /Source S1: handbook\.pdf/i }).first()
    ).toBeVisible({ timeout: 10_000 });
  });

  test("mermaid: a streamed Mermaid fence renders a labeled SVG in the assistant answer", async ({ page }) => {
    await login(page);

    await sendQuestion(page, "MERMAID: show the inventory flow");

    const assistant = page
      .getByRole("log", { name: "Chat messages" })
      .getByRole("article")
      .filter({ hasText: /Here is the diagram/i });
    await expect(assistant).toBeVisible({ timeout: 20_000 });

    const diagram = assistant.getByTestId("mermaid-diagram");
    await expect(diagram).toBeVisible({ timeout: 20_000 });
    await expect(diagram.locator("svg")).toHaveCount(1);
    await expect(diagram).toContainText("Inventory Ready");
    await expect(diagram).toContainText("Archive Stored");
  });

  test("stop: interrupting a slow stream persists the turn as interrupted", async ({ page }) => {
    await login(page);

    // "SLOW" is a stub marker: one content chunk, then the stream stays open.
    await sendQuestion(page, "SLOW: tell me about the coolant interval");

    await expect(
      page.getByText(/coolant interval is 500 hours according to the manual/i)
    ).toBeVisible({ timeout: 20_000 });

    await page.getByRole("button", { name: "Stop generating" }).click();

    // The live turn shows the interrupted state.
    await expect(
      page.locator('[data-interrupted-status="interrupted"]').first()
    ).toBeVisible({ timeout: 10_000 });

    // Durable-turn contract: the interrupted exchange is saved server-side.
    let sessionId: number | null = null;
    await expect
      .poll(
        async () => {
          const id = await findSessionIdByUserContent(page, "SLOW:");
          if (!id) return null;
          const detail = (await (
            await page.request.get(`/api/chat/sessions/${id}`)
          ).json()) as { messages?: Array<{ role: string; status?: string }> };
          const hasInterrupted = (detail.messages ?? []).some(
            (m) => m.role === "assistant" && m.status === "interrupted"
          );
          return hasInterrupted ? id : null;
        },
        { timeout: 15_000 }
      )
      .toBeTruthy();
    sessionId = await findSessionIdByUserContent(page, "SLOW:");
    expect(sessionId).not.toBeNull();

    // Full page load of the session URL: the interrupted turn is still there.
    await page.goto(`/chat/${sessionId}`);
    await expect(
      page.locator('[data-interrupted-status="interrupted"]').first()
    ).toBeVisible({ timeout: 20_000 });
    await expect(
      page.getByText(/coolant interval is 500 hours/i).first()
    ).toBeVisible({ timeout: 10_000 });
  });

  test("reload: a completed exchange restores from the session history", async ({ page }) => {
    await login(page);

    const question = "What does the manual recommend for maintenance?";
    await sendQuestion(page, question);
    await expect(page
      .getByRole("log", { name: "Chat messages" })
      .getByRole("article")
      .filter({ hasText: /Here is the streamed answer/i })).toBeVisible({
      timeout: 20_000,
    });

    // Wait for the durable save (persistTurn) to land, then deep-link it.
    let sessionId: number | null = null;
    await expect
      .poll(async () => {
        sessionId = await findSessionIdByUserContent(page, question);
        return sessionId;
      }, { timeout: 15_000 })
      .toBeTruthy();

    await page.goto(`/chat/${sessionId}`);
    // .first(): the follow-up-suggestions region (issue #573 AC1) may render
    // a suggestion button whose text embeds the question's topic.
    await expect(page.getByText(question).first()).toBeVisible({ timeout: 20_000 });
    await expect(page
      .getByRole("log", { name: "Chat messages" })
      .getByRole("article")
      .filter({ hasText: /Here is the streamed answer/i })).toBeVisible({
      timeout: 20_000,
    });
    await expect(
      page.getByRole("button", { name: /Source S1: handbook\.pdf/i }).first()
    ).toBeVisible({ timeout: 10_000 });
  });

  test("cite: a source citation chip opens the source card", async ({ page }) => {
    await login(page);

    await sendQuestion(page, "Where is the coolant interval documented?");
    const chip = page.getByRole("button", { name: /Source S1: handbook\.pdf/i }).first();
    await expect(chip).toBeVisible({ timeout: 20_000 });

    await chip.click();

    // The SourceSpanPopover opens with the source's metadata...
    await expect(
      page.getByRole("dialog").filter({ hasText: "handbook.pdf" })
    ).toBeVisible({ timeout: 10_000 });
    // ...and the evidence/details pane opens.
    await expect(page.locator('aside[aria-label="Details panel"]')).toBeVisible({
      timeout: 10_000,
    });
  });
});
