import { expect, test } from "@playwright/test";

import { freshEmail, signIn } from "./sign-in";

test("paste a link, follow it, and come back to it from the home page", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 700 });
  await signIn(page, freshEmail());
  const url = `https://example.com/${crypto.randomUUID()}.m3u8`;
  const box = page.getByRole("textbox", { name: "Stream link" });
  const card = page.getByRole("region", { name: "Stream preview" });
  const sideways = () => page.evaluate(() => document.documentElement.scrollWidth);

  await box.fill("https://example.com/not-a-stream");
  await box.press("Enter");
  await expect(card).toContainText("isn't a YouTube, Twitch or HLS stream");

  await box.fill(url);
  await box.press("Enter");
  await expect(card).toContainText("Live", { timeout: 3_000 });
  await expect(card).toContainText("Nobody follows this yet");
  expect(await sideways()).toBeLessThanOrEqual(375);
  await card.getByRole("button", { name: "Follow" }).click();

  await expect(page).toHaveURL(/\/streams\//);
  const header = page.getByRole("region", { name: "Stream" });
  await expect(header.getByRole("heading", { level: 1 })).toHaveText(url);
  expect(await sideways()).toBeLessThanOrEqual(375);
  await header.getByRole("button", { name: "Unfollow" }).click();
  await header.getByRole("button", { name: "Follow" }).click();
  await expect(header.getByRole("button", { name: "Unfollow" })).toBeVisible();

  await page.getByRole("link", { name: "Stakeout" }).click();
  await page.getByRole("list", { name: "Followed streams" }).getByRole("link").click();
  await expect(header.getByRole("button", { name: "Unfollow" })).toBeVisible();
});
