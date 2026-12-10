import { existsSync } from "node:fs";
import { defineConfig } from "@playwright/test";

const systemChrome = "/usr/bin/google-chrome-stable";
const executablePath = existsSync(systemChrome) ? systemChrome : undefined;

export default defineConfig({
  testDir: "./tests",
  fullyParallel: true,
  use: {
    baseURL: "http://127.0.0.1:5173",
    launchOptions: { executablePath },
  },
  webServer: {
    command: "npm run dev",
    url: "http://127.0.0.1:5173",
  },
});
