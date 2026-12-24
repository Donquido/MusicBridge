import { existsSync } from "node:fs";
import { defineConfig } from "@playwright/test";

const systemChrome = "/usr/bin/google-chrome-stable";
const ci = Boolean(process.env.CI);

export default defineConfig({
  testDir: "./tests",
  fullyParallel: true,
  forbidOnly: ci,
  workers: ci ? 2 : undefined,
  use: {
    baseURL: "http://127.0.0.1:5173",
    // Keep mocked external URLs offline. Chromium bypasses proxies for loopback.
    launchOptions: ci
      ? { args: ["--proxy-server=http://127.0.0.1:1"] }
      : { executablePath: existsSync(systemChrome) ? systemChrome : undefined },
  },
  webServer: {
    command: "npm run dev",
    url: "http://127.0.0.1:5173",
  },
});
