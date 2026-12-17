import { expect, test } from "@playwright/test";

import { freshEmail, signIn } from "./sign-in";
import { card, followStream, moment, seed } from "./stream";

const store = (streamId: string, ...moments: ReturnType<typeof moment>[]) =>
  seed("moments.py", streamId, moments);

const announce = (streamId: string, ...moments: ReturnType<typeof moment>[]) =>
  store(streamId, ...moments.map((m) => ({ ...m, publish: true })));

test("moments appear, extend and arrive late without the reader losing their place", async ({
  page,
}) => {
  await signIn(page, freshEmail());
  await expect(page.getByRole("button", { name: "Account" })).toBeVisible();
  const streamId = await followStream(page);
  const seeded = Array.from({ length: 30 }, (_, i) => moment(`Seeded ${i}`, 100 + i * 10));
  store(streamId, ...seeded);
  await page.setViewportSize({ width: 375, height: 700 });
  const connected = page.waitForResponse((r) => r.url().endsWith("/events"));

  await page.goto(`/streams/${streamId}`);
  await connected;
  await expect(card(page, "Seeded 29")).toBeVisible();

  announce(streamId, moment("Breaking", 1000));
  await expect(card(page, "Breaking")).toBeVisible({ timeout: 5000 });
  await expect(page.getByRole("article").first()).toContainText("Breaking");

  const reading = card(page, "Seeded 20");
  await reading.evaluate((element) => element.scrollIntoView());
  const where = async () => (await reading.boundingBox())!.y;
  const before = await where();

  announce(streamId, moment("Came in late", 355));
  await expect(card(page, "Came in late")).toBeAttached({ timeout: 5000 });
  await expect.poll(where).toBeCloseTo(before, 0);
  await expect(page.getByRole("button", { name: /new moment/ })).toBeHidden();

  const scrolled = await page.evaluate(() => window.scrollY);
  announce(streamId, { ...seeded[20], title: "Still going", end: seeded[20].start + 60 });
  await expect(card(page, "Still going")).toBeVisible({ timeout: 5000 });
  expect(await page.evaluate(() => window.scrollY)).toBe(scrolled);
  const extended = card(page, "Still going");
  expect((await extended.boundingBox())!.y).toBeCloseTo(before, 0);

  announce(streamId, moment("Newest", 2000));
  const pill = page.getByRole("button", { name: "1 new moment" });
  await expect(pill).toBeVisible({ timeout: 5000 });
  expect((await extended.boundingBox())!.y).toBeCloseTo(before, 0);
  await pill.click();
  await expect(card(page, "Newest")).toBeInViewport();
  await expect(pill).toBeHidden();

  await expect(async () => {
    await page.mouse.wheel(0, 5000);
    await expect(card(page, "Seeded 0")).toBeInViewport({ timeout: 100 });
  }).toPass();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
});
