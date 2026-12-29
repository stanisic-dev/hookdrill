import { existsSync, readFileSync } from "node:fs";
import { defineConfig } from "@playwright/test";

// The key that `make setup` wrote. In this process only, never in a report.
if (!process.env.HOOKDRILL_KEY && existsSync("../.env"))
  process.env.HOOKDRILL_KEY = /^HOOKDRILL_BOOTSTRAP_API_KEY=(.+)$/m.exec(readFileSync("../.env", "utf8"))?.[1];

export default defineConfig({
  testDir: "e2e",
  timeout: 90_000,
  expect: { timeout: 10_000 },
  // One after the other: the scenarios share one test receiver, and only one may run at a time.
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: 0, // a test that passes the second time has found something
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: process.env.HOOKDRILL_URL ?? "http://localhost:8000",
    viewport: { width: 1440, height: 900 },
    screenshot: "only-on-failure",
    // No trace files: they would contain the API key.
    trace: "off",
  },
});
