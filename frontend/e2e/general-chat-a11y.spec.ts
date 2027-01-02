import { expect, test, type Page } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { assertAxeVersion } from "./axe-version-gate.mjs";
import { signOutChannelName } from "../src/lib/general-chat-signout-channel";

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

async function stubEmbeddedChat(
  page: Page,
  options: {
    enabled?: boolean;
    revoked?: () => boolean;
    longTranscript?: boolean;
    pdfExport?: boolean;
    webAvailable?: boolean;
    webOff?: () => boolean;
  } = {},
) {
  const thread = { id: "sample", title: "Synthetic conversation", mode: options.webAvailable ? "auto" : "off", updated_at: 1700000000 };
  const transcriptText = "This synthetic transcript keeps the conversation long enough to scroll. ";
  const finalAnswer = [
    "```",
    `sample[0] = "${"example".repeat(40)}"`,
    "```",
    "",
    "End of the example.",
  ].join("\n");
  const messages = options.longTranscript
    ? Array.from({ length: 24 }, (_, index) => {
        const role = index % 2 === 0 ? "user" : "assistant";
        const label = role === "user" ? "Transcript question" : "Transcript answer";
        return {
          role,
          content: index === 23 ? finalAnswer : `${label} ${index + 1}: ${transcriptText.repeat(4)}`,
          sources: [],
          queries: [],
        };
      })
    : [{
        role: "assistant",
        content: 'Synthetic secret <img src=x onerror="window.e2eInjected=1"> ![tracker](https://example.com/tracker.png) [bad](javascript:alert(1))',
        sources: [{
          id: 1,
          title: "Synthetic owner-only source",
          url: "https://example.test/source",
          publisher: "E2E fixture",
          passage: "This supporting passage is synthetic and scoped to the signed-in test member.",
          location: "page 4",
        }],
        queries: [],
      }];
  await page.route("**/api/general-chat/capabilities*", (route) => route.fulfill({
    json: { enabled: options.enabled !== false, embedded: true, ready: true },
  }));
  await page.route("**/api/general-chat/launch", (route) => route.fulfill({ json: { token: "synthetic-grant", origin: "" } }));
  await page.route("**/api/general/config", (route) => options.revoked?.()
    ? route.fulfill({ status: 401, json: { detail: "revoked" } })
    : route.fulfill({ json: {
      models: ["e2e-local-model"],
      web_available: options.webAvailable === true,
      preference_key: "e2e-member",
      web_off: options.webOff?.() ?? false,
      limits: {
        threads: 40,
        messages: 80,
        attachments: 12,
        attachment_bytes: 8 * 1024 * 1024,
        projects: 12,
        files_per_project: 80,
        project_bytes: 32 * 1024 * 1024,
        revisions_per_project: 60,
      },
    } }));
  await page.route("**/api/general/preferences", (route) => route.fulfill({ json: { web_off: false } }));
  await page.route("**/api/general/tools", (route) => route.fulfill({ json: {
    documents: options.pdfExport ? ["pdf"] : [],
    vision: false,
    ocr: false,
    image: false,
    transcription: false,
    speech: false,
    video: false,
  } }));
  // The workspace rail loads projects as soon as the scoped General Chat
  // transport mounts, even when a test does not open the canvas.
  await page.route("**/api/general/projects**", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/general/threads", (route) => route.fulfill({ json: [thread] }));
  await page.route("**/api/general/threads/sample", (route) => route.fulfill({ json: {
    ...thread,
    messages,
    files: [],
  } }));
  await page.route("**/api/general/threads/sample/mode", (route) => route.fulfill({ json: { mode: "off" } }));
}

test.describe("embedded General Chat shell", () => {
  test("mobile keyboard retry keeps the original turn and draft", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await stubEmbeddedChat(page);
    const bodies: string[] = [];
    await page.route("**/api/general/threads/sample/turn", async (route) => {
      const body = route.request().postData() ?? "";
      bodies.push(body);
      if (bodies.length === 1) {
        await route.abort("connectionreset");
        return;
      }
      const { request_key: turn_id } = JSON.parse(body);
      const events = [
        { type: "delta", turn_id, seq: 1, text: "Recovered response" },
        { type: "done", turn_id, seq: 2 },
      ];
      await route.fulfill({
        contentType: "application/x-ndjson",
        body: events.map((event) => JSON.stringify(event)).join("\n") + "\n",
      });
    });
    await loginMeridian(page);
    await page.goto(`${site}/general-chat`);
    const composer = page.getByLabel("Message General Chat");
    const draft = "Keep this request on retry";
    await composer.fill(draft);
    await composer.press("Enter");
    const retry = page.getByRole("button", { name: "Retry", exact: true });
    await expect(retry).toBeEnabled();
    await expect(composer).toHaveValue(draft);
    expect(bodies).toHaveLength(1);
    await retry.focus();
    await page.keyboard.press("Enter");
    await expect(page.getByText("Recovered response", { exact: true })).toBeVisible();
    await expect(composer).toHaveValue("");
    expect(bodies).toHaveLength(2);
    expect(bodies[1]).toBe(bodies[0]);
    expect(JSON.parse(bodies[0])).toMatchObject({ request_key: expect.any(String), message: draft, mode: "off" });
    expect(JSON.parse(bodies[0]).request_key).toBeTruthy();
    await expect(page.getByText(draft, { exact: true })).toHaveCount(1);
  });

  test("Continue after reload binds only the saved answer and a fresh key", async ({ page }) => {
    await stubEmbeddedChat(page, { webAvailable: true });
    const turns: Record<string, unknown>[] = [];
    let savedMessages: Record<string, unknown>[] = [];
    const planRequests: string[] = [];
    page.on("request", (request) => {
      const pathname = new URL(request.url()).pathname;
      if (pathname.endsWith("/api/general/threads/sample/plan")) planRequests.push(pathname);
    });
    await page.route("**/api/general/threads/sample", (route) => route.fulfill({
      json: {
        id: "sample", title: "Synthetic conversation", mode: "auto", updated_at: 1700000000,
        files: [], messages: savedMessages,
      },
    }));
    const question = "Keep this answer going";
    await page.route("**/api/general/threads/sample/turn", async (route) => {
      const input = route.request().postDataJSON();
      turns.push(input);
      const turn_id = input.request_key;
      const partial = turns.length === 1;
      const events = partial
        ? [
            { type: "delta", turn_id, seq: 1, text: "Partial answer" },
            { type: "incomplete", turn_id, seq: 2, reason: "length", message_id: 42 },
          ]
        : [
            { type: "delta", turn_id, seq: 1, text: "Completed answer" },
            { type: "done", turn_id, seq: 2 },
          ];
      if (partial) {
        savedMessages = [
          { id: 41, role: "user", content: question, sources: [], queries: [] },
          {
            id: 42, role: "assistant", content: "Partial answer", incomplete: true,
            continue_available: true, continue_requires_selection: false, sources: [], queries: [],
          },
        ];
      }
      await route.fulfill({
        contentType: "application/x-ndjson",
        body: events.map((event) => JSON.stringify(event)).join("\n") + "\n",
      });
    });
    await loginMeridian(page);
    await page.goto(`${site}/general-chat`);
    const composer = page.getByLabel("Message General Chat");
    await composer.fill(question);
    await composer.press("Enter");
    const resume = page.getByRole("button", { name: "Continue", exact: true });
    await expect(resume).toBeEnabled();
    await page.reload();
    await expect(page.getByText("Partial answer", { exact: true })).toBeVisible();
    await expect(page.getByText(/incomplete because it reached a response limit/)).toBeVisible();
    await expect(resume).toBeEnabled();
    expect(turns).toHaveLength(1);
    await composer.fill("An unrelated unsent draft");
    await resume.click();
    await expect(page.getByText("Completed answer", { exact: true })).toBeVisible();
    await expect(composer).toHaveValue("An unrelated unsent draft");
    expect(turns).toHaveLength(2);
    expect(turns[0]).toMatchObject({ message: question, mode: "auto", request_key: expect.any(String) });
    expect(turns[1]).toEqual({
      continue_from: 42, message: "Continue the interrupted answer.", request_key: expect.any(String),
    });
    expect(turns[1].request_key).toBeTruthy();
    expect(turns[1].request_key).not.toBe(turns[0].request_key);
    expect(planRequests).toEqual([]);
  });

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

  for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
    test(`a sign-out received on a different route prevents a new grant at ${viewport.width}px`, async ({ page }) => {
      await page.setViewportSize(viewport);
      await stubEmbeddedChat(page);
      let launches = 0;
      page.on("request", (request) => {
        if (new URL(request.url()).pathname.endsWith("/api/general-chat/launch")) launches += 1;
      });
      const login = page.waitForResponse((response) =>
        response.request().method() === "POST" && new URL(response.url()).pathname.endsWith("/api/auth/login"),
      );
      await loginMeridian(page);
      const { user } = await (await login).json();
      expect(user.id).toBeGreaterThan(0);
      const compact = viewport.width < 760;
      await expect(page.getByRole(compact ? "button" : "link", { name: compact ? "More navigation options" : "General Chat", exact: true })).toBeVisible();
      await expect(page).not.toHaveURL(/\/general-chat$/);
      const sender = await page.context().newPage();
      try {
        await sender.setViewportSize(viewport);
        await stubEmbeddedChat(sender);
        // Keep the stub's global login switch unchanged for other tests.
        await sender.route("**/api/auth/refresh/logout", (route) =>
          route.fulfill({ json: { general_chat_revoked: true } }),
        );
        await sender.goto(page.url());
        if (compact) await sender.getByRole("button", { name: "More navigation options" }).click();
        const logout = sender.getByRole("button", { name: "Log out", exact: true });
        await expect(logout).toBeVisible();
        // Install a sentinel after the real off-route listener. Await delivery
        // across the two tabs before navigating the recipient into General Chat.
        const delivered = await page.evaluateHandle(({ name, userId }) => {
          const receiver = new BroadcastChannel(name);
          const result = new Promise<boolean>((resolve) => {
            const deadline = window.setTimeout(() => {
              receiver.close();
              resolve(false);
            }, 8000);
            receiver.onmessage = ({ data }) => {
              if (data?.type !== "account-signout" || data.phase !== "final" || data.userId !== userId) return;
              window.clearTimeout(deadline);
              receiver.close();
              resolve(true);
            };
          });
          return { result };
        }, { name: signOutChannelName(site), userId: user.id });
        const signedOut = sender.waitForResponse((response) =>
          response.request().method() === "POST" && response.url().endsWith("/api/auth/refresh/logout"),
        );
        await logout.click();
        expect((await signedOut).ok()).toBe(true);
        await page.bringToFront();
        expect(await delivered.evaluate((value) => value.result)).toBe(true);
        await delivered.dispose();
      } finally {
        await sender.close();
      }
      // Open the menu with the peer notice still on screen. A toast at the
      // bottom intercepted this click on phones even though More was visible.
      await expect(page.getByRole("button", { name: "Sign in again", exact: true })).toBeVisible();
      if (compact) await page.getByRole("button", { name: "More navigation options" }).click();
      const link = page.getByRole(compact ? "button" : "link", { name: "General Chat", exact: true });
      await link.focus();
      await page.keyboard.press("Enter");
      const notice = page.getByRole("alert").filter({ hasText: /sign in again/i });
      await expect(notice).toBeVisible();
      await notice.getByRole("button", { name: "Sign in again", exact: true }).click({ trial: true });
      await expect(page.getByLabel("Message General Chat")).toHaveCount(0);
      expect(launches).toBe(0);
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

  for (const viewport of [
    { width: 320, height: 568 },
    { width: 390, height: 844 },
    { width: 1280, height: 800 },
    { width: 1772, height: 950 },
    { width: 1920, height: 1200 },
  ]) {
    test(
      `expanded Activity dock stays below a long transcript at ${viewport.width}px and restores focus`,
      async ({ page }) => {
        await page.setViewportSize(viewport);
        // Keep the shell's job polling and focus lifecycle, without mutating
        // the stub's shared jobs or relying on an administrator's reindex row.
        const jobs = Array.from({ length: 5 }, (_, index) => ({
          id: index + 1,
          family: "kms",
          title: `Synthetic job ${index + 1}`,
          status: "running",
          vault_id: 1,
          created_at: "2026-01-01T00:00:00Z",
        }));
        let omitActivityRows = false;
        await page.route("**/api/activity/jobs*", (route) => route.fulfill({
          json: {
            jobs: omitActivityRows ? [] : jobs,
            upload_history: [],
            change_token: omitActivityRows ? "empty" : "active",
            changed: true,
          },
        }));
        await stubEmbeddedChat(page, { longTranscript: true });
        await loginMeridian(page);
        await page.goto(`${site}/general-chat`);

        const conversation = page.getByRole("region", { name: "Conversation" });
        const activity = page.getByRole("region", { name: "Activity" });
        const composer = page.getByLabel("Message General Chat");
        await expect(conversation.locator("article")).toHaveCount(24);
        const lastAnswer = conversation.locator("article").last();
        await expect(lastAnswer.locator("pre code")).toContainText("sample[0]");
        await expect(composer).toBeVisible();
        const activityToggle = activity.getByRole("button", { name: /activity/i });
        // The tray starts collapsed on mobile. Its rows don't mount until
        // the header is activated, and the header is always expand-only.
        await activityToggle.click();
        await expect(activityToggle).toHaveAttribute("aria-expanded", "true");
        await expect(activity.getByRole("listitem")).toHaveCount(5, {
          timeout: 20_000,
        });

        const transcriptBox = await conversation.boundingBox();
        const composerBox = await composer.boundingBox();
        const activityBox = await activity.boundingBox();
        expect(
          transcriptBox,
          "General Chat transcript must have measurable geometry",
        ).not.toBeNull();
        expect(composerBox, "General Chat composer must have measurable geometry").not.toBeNull();
        expect(activityBox, "Activity dock must have measurable geometry").not.toBeNull();
        if (!transcriptBox || !composerBox || !activityBox) {
          throw new Error("missing geometry box");
        }

        expect(transcriptBox.height).toBeGreaterThan(0);
        expect(transcriptBox.y + transcriptBox.height).toBeLessThanOrEqual(composerBox.y + 1);
        expect(transcriptBox.y + transcriptBox.height).toBeLessThanOrEqual(activityBox.y + 1);
        expect(composerBox.y + composerBox.height).toBeLessThanOrEqual(activityBox.y + 1);
        expect(activityBox.x).toBeGreaterThanOrEqual(0);
        expect(activityBox.x + activityBox.width).toBeLessThanOrEqual(viewport.width + 1);
        expect(activityBox.y + activityBox.height).toBeLessThanOrEqual(viewport.height + 1);
        expect(activityBox.height).toBeLessThan(viewport.height / 2);
        await expect(composer).toBeInViewport({ ratio: 1 });
        await expect(page.getByRole("button", { name: "Send message" })).toBeInViewport({ ratio: 1 });
        const closingLine = lastAnswer.getByText("End of the example.", { exact: true });
        await closingLine.scrollIntoViewIfNeeded();
        await expect(closingLine).toBeInViewport();
        await expect(lastAnswer.getByRole("button", { name: "Copy response" })).toBeVisible();
        await expect(conversation.getByLabel("Export title")).toHaveCount(0);
        await expect(conversation.getByText(/export is unavailable|speech is unavailable/i)).toHaveCount(0);
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);

        const jobList = activity.getByRole("list", { name: "Background jobs" });
        await jobList.focus();
        await expect(jobList).toBeFocused();
        omitActivityRows = true;
        await expect(activity.getByRole("listitem")).toHaveCount(0, {
          timeout: 20_000,
        });
        await expect(activityToggle).toBeFocused();
        await activity.getByRole("button", { name: "Hide" }).click();
        await expect(activityToggle).toBeFocused();
        await expect(activityToggle).toHaveAttribute("aria-expanded", "false");
      },
    );
  }
});

test.describe("General Chat member workflows", () => {
  test("Escape returns focus to the right reply's export button", async ({ page }) => {
    await page.setViewportSize({ width: 1022, height: 622 });
    await stubEmbeddedChat(page, { longTranscript: true, pdfExport: true });
    await loginMeridian(page);
    await page.goto(`${site}/general-chat`);
    const transcript = page.getByRole("region", { name: "Conversation" });
    const buttons = transcript.getByRole("button", { name: "Export response" });
    await expect(buttons).toHaveCount(12);
    const trigger = buttons.last();
    await trigger.press("Enter");
    const options = transcript.getByRole("group", { name: "Export options" });
    await expect(options.getByLabel("Download response as")).toHaveValue("pdf");
    await page.keyboard.press("Tab");
    await expect(options.getByLabel("Download response as")).toBeFocused();
    await page.keyboard.press("Tab");
    const title = options.getByLabel("Export title");
    await expect(title).toBeFocused();
    await title.fill("Local notes");
    await page.keyboard.press("Escape");
    await expect(options).toHaveCount(0);
    await expect(trigger).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(title).toHaveValue("Local notes");
    await options.getByText("Use a structured document specification").press("Enter");
    await options.getByLabel("JSON object for local document authoring").press("Escape");
    await expect(trigger).toHaveAttribute("aria-expanded", "false");
    await expect(trigger).toBeFocused();
  });

  test("temporary conversation uses the scoped temporary grant and omits project controls", async ({ page }) => {
    let temporaryHeader: string | undefined;
    let scopedAuthorization: string | undefined;
    await stubEmbeddedChat(page, { webAvailable: true });
    await page.route("**/api/general/threads", async (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ json: [{ id: "sample", title: "Synthetic conversation", mode: "off", updated_at: 1700000000 }] });
      temporaryHeader = route.request().headers()["x-general-temporary"];
      scopedAuthorization = route.request().headers().authorization;
      await route.fulfill({ json: {
        id: "temporary-e2e",
        title: "Temporary conversation",
        mode: "off",
        updated_at: 1700000001,
        saved: false,
        temporary: true,
      } });
    });
    await loginMeridian(page);
    await page.goto(`${site}/general-chat`);

    await page.getByText("Temporary chat", { exact: true }).click();
    await expect(page.getByText("Kept in memory only. Ends when you close the chat, sign out, or the session expires. Maximum 24 hours.")).toBeVisible();
    await page.getByRole("button", { name: "Start temporary chat" }).click();

    await expect(page.getByRole("heading", { name: "Temporary conversation" })).toBeVisible();
    await expect(page.getByText("Temporary · No saved history · Ends with this session", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "End temporary chat" })).toBeVisible();
    const sidebar = page.getByRole("complementary", { name: "General Chat navigation" });
    await expect(sidebar.getByText("Temporary conversation", { exact: true })).toHaveCount(0);
    await expect(sidebar.getByText("Synthetic conversation", { exact: true })).toBeVisible();
    await expect(page.locator(".gc-project-slot")).toBeHidden();
    expect(temporaryHeader).toBe("1");
    expect(scopedAuthorization).toBe("Bearer synthetic-grant");
  });

  test("project can be created, edited into a version, closed, and reopened in Canvas", async ({ page }) => {
    const original = "a".repeat(32);
    const updated = "b".repeat(32);
    const project = { id: "c".repeat(32), name: "Launch notes", head: original };
    const projectsPath = `${site}/api/general/projects`;
    const detailPath = `${projectsPath}/${project.id}`;
    const text = "First line\nEdited line\n";
    const initialVersion = `Version ${original.slice(0, 8)}`;
    const savedVersion = `Version ${updated.slice(0, 8)}`;
    const created = { id: original, parent: null, digest: "d".repeat(64), created_at: 1700000000 };
    const edited = { id: updated, parent: original, digest: "e".repeat(64), created_at: 1700000001 };
    type SubmittedFile = { path: string; media_type: string; content_base64: string };
    let savedFiles: SubmittedFile[] = [];
    let projectCreated = false;
    let savedHead = "";
    const writeGrants: string[] = [];

    await stubEmbeddedChat(page);
    await page.route("**/api/general/projects**", async (route) => {
      const request = route.request();
      const { pathname } = new URL(request.url());
      if (request.method() === "POST") writeGrants.push(request.headers().authorization);
      if (pathname === projectsPath && request.method() === "POST") {
        projectCreated = request.postDataJSON().name === project.name;
        await route.fulfill({ json: project, status: projectCreated ? 200 : 400 });
      } else if (pathname === projectsPath) {
        await route.fulfill({ json: projectCreated ? [project] : [] });
      } else if (pathname === detailPath) {
        const latest = project.head === original ? created : edited;
        await route.fulfill({ json: {
          project_id: project.id, revision_id: latest.id, parent: latest.parent, head: project.head,
          manifest_digest: latest.digest, instructions: "", selected_paths: [],
          files: savedFiles.map((file) => ({
            ...file, size: Buffer.byteLength(file.content_base64, "base64"), sha256: "f".repeat(64),
          })),
        } });
      } else if (pathname === `${detailPath}/revisions` && request.method() === "POST") {
        const body = request.postDataJSON();
        savedHead = body.expected_head;
        if (savedHead !== project.head || !body.request_key) {
          await route.fulfill({ status: 409, json: { detail: "Missing revision key or stale project" } });
          return;
        }
        savedFiles = body.files;
        project.head = updated;
        await route.fulfill({ json: { revision_id: updated } });
      } else if (pathname === `${detailPath}/revisions`) {
        await route.fulfill({ json: project.head === original ? [created] : [edited, created] });
      } else if (pathname === `${detailPath}/runs`) {
        await route.fulfill({ json: [] });
      } else {
        await route.fulfill({ status: 404, json: { detail: "Synthetic project route not found" } });
      }
    });
    await loginMeridian(page);
    await page.goto(`${site}/general-chat`);

    await expect(page.getByLabel("Message General Chat")).toBeEnabled();
    // Exercise the chat and project quotas from the same /general/config reply.
    const chatQuota = page.getByText("1 of 40 chats", { exact: true });
    await chatQuota.click();
    await expect(page.getByText(/Each chat holds 80 messages and 12 attachments of up to 8 MiB each/)).toBeVisible();
    await chatQuota.click();
    const storage = page.getByLabel("Project storage limits");
    await expect(storage.getByText("Projects 0/12")).toBeVisible();
    await expect(storage.getByText("Files 0/80")).toBeVisible();
    await expect(storage.getByText("Version 0 B / 32.0 MiB")).toBeVisible();
    await expect(storage.getByText("Revisions 0/60")).toBeVisible();
    await page.getByLabel("New project name").fill(project.name);
    await page.getByRole("button", { name: "Create", exact: true }).click();
    const canvas = page.getByRole("region", { name: "Project files, checks, and preview" });
    await expect(canvas.getByRole("heading", { name: project.name })).toBeVisible();
    await expect(canvas.getByText(initialVersion, { exact: true })).toBeVisible();
    await canvas.getByLabel("New file path").fill("notes.md");
    await canvas.getByRole("button", { name: "New file", exact: true }).click();
    const editor = canvas.getByLabel("Edit notes.md");
    await expect(editor).toHaveValue("");
    await editor.fill(text);
    await canvas.getByRole("button", { name: "Save version" }).click();
    await expect(canvas.getByText("Saved a new project version.")).toBeVisible();
    await expect(canvas.getByText(savedVersion, { exact: true })).toBeVisible();
    expect(savedHead).toBe(original);
    expect(savedFiles).toHaveLength(1);
    expect(savedFiles[0].path).toBe("notes.md");
    expect(Buffer.from(savedFiles[0].content_base64, "base64").toString("utf8")).toBe(text);
    expect(writeGrants).toEqual(["Bearer synthetic-grant", "Bearer synthetic-grant"]);

    await canvas.getByRole("button", { name: "Close project canvas" }).click();
    await expect(canvas).toBeHidden();
    // A full reload rules out showing the editor's in-memory draft on reopen.
    await page.reload();
    await expect(page.getByLabel("Message General Chat")).toBeEnabled();
    await page.getByLabel("Choose a project").selectOption(project.id);
    await page.getByRole("button", { name: "Open canvas", exact: true }).click();
    await expect(canvas.getByText(savedVersion, { exact: true })).toBeVisible();
    await expect(editor).toHaveValue(text);
  });

  test("Web off is remembered for this member and source passages remain available in history", async ({ page }) => {
    let savedWebOff = false;
    await stubEmbeddedChat(page, { webAvailable: true, webOff: () => savedWebOff });
    await page.route("**/api/general/preferences", async (route) => {
      if (route.request().method() === "POST") savedWebOff = Boolean((route.request().postDataJSON() as { web_off?: boolean }).web_off);
      await route.fulfill({ json: { web_off: savedWebOff } });
    });
    await loginMeridian(page);
    await page.goto(`${site}/general-chat`);

    const current = page.getByRole("heading", { name: "Synthetic conversation", exact: true });
    const research = page.getByRole("combobox", { name: "Web research mode" });
    await expect(current).toBeVisible();
    await expect(research).toHaveValue("auto");
    await research.selectOption("off");
    await expect.poll(() => savedWebOff).toBe(true);
    await expect.poll(() => page.evaluate(() => localStorage.getItem("gc-web-off:e2e-member"))).toBe("1");
    await expect(research).toBeEnabled();
    await expect(research).toHaveValue("off");

    // Reopen an Auto thread without the local hint. The member preference
    // from config must win, while sources already in history remain readable.
    await page.evaluate(() => localStorage.removeItem("gc-web-off:e2e-member"));
    await page.reload();
    await expect(current).toBeVisible();
    await expect(research).toBeEnabled();
    await expect(research).toHaveValue("off");
    await page.getByText("Sources", { exact: true }).click();
    const passage = page.getByText("Read supporting passage · page 4");
    await passage.click();
    await expect(page.getByText("This supporting passage is synthetic and scoped to the signed-in test member.")).toBeVisible();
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
  await page.route("**/api/general/preferences", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ web_off: false }) }),
  );
  await page.route("**/api/general/tools", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      documents: [], vision: false, ocr: false, image: false, transcription: false, speech: false, video: false,
    }) }),
  );
  await page.route("**/api/general/projects**", (route) =>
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

      await expect(page.getByText("Public searches can use topics from this chat and its files. Files stay local.")).toBeVisible();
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
        const modal = page.getByRole("dialog", { name: "Conversations" });
        await expect(modal).toBeVisible();
        expect(await modal.evaluate((element) => element.matches(":modal"))).toBe(true);
        await page.locator(".gc-composer-zone textarea").first().evaluate((element) => (element as HTMLElement).focus());
        await expect(closeButton).toBeFocused();
        await page.keyboard.press("Tab");
        expect(await sidebar.evaluate((element) => element.contains(document.activeElement))).toBe(true);
        const openDrawerViolations = await runAxe(page);
        expect(openDrawerViolations.map((violation) => violation.id).join(", ")).toBe("");
        const search = page.getByPlaceholder("Search conversations");
        await search.focus();
        await expect(search).toHaveCSS("outline-style", "solid");
        await expect(search).toHaveCSS("outline-color", "rgb(23, 107, 86)");
        await closeButton.click();
        await expect(menuButton).toBeFocused();
        await menuButton.click();
        await expect(closeButton).toBeFocused();
        await page.keyboard.press("Escape");
        await expect(modal).toBeHidden();
        await expect(menuButton).toBeFocused();
      }
    });
  }

  test("can collapse and reopen desktop conversation navigation by keyboard", async ({ page }) => {
    await prepareGeneralChat(page, 1280, 800);
    const sidebar = page.getByRole("complementary", { name: "General Chat navigation" });
    const search = page.getByPlaceholder("Search conversations");
    await search.fill("topic");
    await sidebar.getByRole("button", { name: "Close conversation list" }).focus();
    await page.keyboard.press("Enter");
    await expect(sidebar).toBeHidden();
    const reopen = page.getByRole("button", { name: "Open conversation list" });
    await expect(reopen).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(sidebar).toBeVisible();
    await expect(search).toBeFocused();
    await expect(search).toHaveValue("topic");
  });

  test("hands keyboard focus across navigation breakpoint changes", async ({ page }) => {
    await prepareGeneralChat(page, 1280, 800);

    const desktopSearch = page.getByPlaceholder("Search conversations");
    await desktopSearch.focus();
    await expect(desktopSearch).toBeFocused();

    await page.setViewportSize({ width: 760, height: 800 });
    const mobileMenu = page.getByRole("button", { name: "Open conversation list" });
    await expect(mobileMenu).toBeFocused();
    await expect(page.getByRole("dialog", { name: "Conversations" })).toBeHidden();

    await mobileMenu.click();
    const closeButton = page.getByRole("button", { name: "Close conversation list" });
    await expect(closeButton).toBeFocused();
    const modal = page.getByRole("dialog", { name: "Conversations" });
    await expect(modal).toBeVisible();
    // Click the exposed backdrop, outside the 290px drawer.
    await page.mouse.click(700, 200);
    await expect(modal).toBeHidden();
    await expect(mobileMenu).toBeFocused();

    await mobileMenu.click();
    await expect(closeButton).toBeFocused();
    const drawerSearch = page.getByPlaceholder("Search conversations");
    await drawerSearch.focus();
    await page.setViewportSize({ width: 1280, height: 800 });
    await expect(modal).toBeHidden();
    await expect(desktopSearch).toBeFocused();

    await page.setViewportSize({ width: 760, height: 800 });
    await expect(mobileMenu).toBeFocused();
    await page.setViewportSize({ width: 1280, height: 800 });
    await expect(desktopSearch).toBeFocused();

    const composer = page.locator(".gc-composer-zone textarea").first();
    await composer.focus();
    await page.setViewportSize({ width: 760, height: 800 });
    await expect(composer).toBeFocused();
  });
});
