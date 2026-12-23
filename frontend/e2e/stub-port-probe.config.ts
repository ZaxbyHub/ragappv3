import { defineConfig } from "@playwright/test";
import browserConfig from "./playwright.config";

// Keep the real stub startup entry. This probe needs neither Vite nor a browser.
const [stub] = Array.isArray(browserConfig.webServer) ? browserConfig.webServer : [];
if (!stub) throw new Error("Playwright stub startup configuration is missing");

export default defineConfig({
  testDir: ".",
  testMatch: "stub-port.probe.ts",
  timeout: 5_000,
  workers: 1,
  webServer: stub,
});
