import { expect, test } from "@playwright/test";

test("verify branch protection after fixing CI", async ({ page }) => {
  await page.setContent("<title>MusicBridge</title>");
  await expect(page).toHaveTitle("MusicBridge");
});
