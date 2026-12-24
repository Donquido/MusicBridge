import { expect, test } from "@playwright/test";

test("intentional CI failure to verify the Playwright artifact", async ({
  page,
}) => {
  await page.setContent("<title>MusicBridge</title>");
  expect(await page.title()).toBe("Intentional CI failure");
});
