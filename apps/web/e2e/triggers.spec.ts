import { expect, test } from "@playwright/test";

import { freshEmail, signIn } from "./sign-in";

test("from a link to an active trigger in under a minute, then manage it", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 700 });
  await signIn(page, freshEmail());
  const panel = page.getByRole("region", { name: "Triggers" });
  const box = panel.getByRole("textbox", { name: "New trigger" });
  const items = panel.getByRole("listitem");
  const sideways = () => page.evaluate(() => document.documentElement.scrollWidth);

  const started = Date.now();
  const link = page.getByRole("textbox", { name: "Stream link" });
  await link.fill(`https://example.com/${crypto.randomUUID()}.m3u8`);
  await link.press("Enter");
  await page.getByRole("button", { name: "Follow" }).click();
  await expect(box).toBeFocused();
  await box.fill("the release ships");
  await box.press("Enter");
  await expect(items).toContainText("Someone says: the release ships");
  await items.getByLabel("Alert me").selectOption("repeating");
  await items.getByRole("button", { name: "Save" }).click();
  await expect(items.getByRole("button", { name: "Pause" })).toBeVisible();
  expect(Date.now() - started).toBeLessThan(60_000);

  await items.getByRole("button", { name: "Pause" }).click();
  await expect(items).toContainText("Paused");
  await items.getByRole("button", { name: "Resume" }).click();
  await expect(items.getByRole("button", { name: "Pause" })).toBeVisible();

  await items.getByRole("button", { name: "Edit" }).click();
  await items.getByRole("textbox", { name: "Trigger text" }).fill("the demo breaks");
  await items.getByRole("button", { name: "Update" }).click();
  await expect(items).toContainText("Someone says: the demo breaks");
  await items.getByRole("button", { name: "Save" }).click();
  await page.reload();
  await expect(items).toContainText("the demo breaksActive");

  await box.fill("a red hat appears on screen");
  await box.press("Enter");
  await expect(panel.getByRole("alert")).toHaveText("We only listen to the stream.");
  expect(await sideways()).toBeLessThanOrEqual(375);

  const chip = panel.getByRole("button", { name: "When it gets exciting" });
  const pressed = await chip.getAttribute("aria-pressed");
  await chip.click();
  await expect(chip).toHaveAttribute("aria-pressed", pressed === "true" ? "false" : "true");

  const header = page.getByRole("region", { name: "Stream" });
  await header.getByRole("button", { name: "Unfollow" }).click();
  await expect(header).toContainText("deletes your 1 trigger");
  await header.getByRole("button", { name: "Keep following" }).click();
  await items.getByRole("button", { name: "Delete" }).click();
  await expect(items).toHaveCount(0);
  await header.getByRole("button", { name: "Unfollow" }).click();
  await expect(header.getByRole("button", { name: "Follow" })).toBeVisible();
});
