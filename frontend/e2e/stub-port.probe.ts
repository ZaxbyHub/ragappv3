import { expect, test } from "@playwright/test";

test("the launched stub serves its health route", async ({ request }) => {
  console.log("STUB_PORT_PROBE_EXECUTED");
  const hosts = process.env.STUB_PROBE_HOST === "both" ? ["127.0.0.1", "[::1]"] : ["127.0.0.1"];
  const port = process.env.E2E_STUB_PORT || "9090";
  for (const host of hosts) {
    const response = await request.get(`http://${host}:${port}/api/health`);
    expect(response.ok()).toBe(true);
    expect(await response.json()).toMatchObject({ status: "ok", version: "e2e-stub" });
  }
});
