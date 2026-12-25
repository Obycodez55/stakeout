import { chromium, expect, test } from "@playwright/test";

import { freshEmail, signIn } from "./sign-in";

const apiUrl = `http://localhost:${process.env.E2E_API_PORT ?? "8100"}`;

test("the home page lists a followed stream as live", async ({ page }) => {
  await signIn(page, freshEmail());
  await expect(page.getByText("You don't follow any streams yet.")).toBeVisible();
  const { token } = await (await page.request.get("/api/token")).json();
  const url = `https://example.com/${crypto.randomUUID()}.m3u8`;
  const followed = await page.request.post(`${apiUrl}/v1/follows`, {
    headers: { Authorization: `Bearer ${token}` },
    data: { url },
  });
  expect(followed.status()).toBe(201);

  await page.reload();

  const stream = page.getByRole("list", { name: "Followed streams" }).getByRole("listitem");
  await expect(stream).toContainText(url);
  await expect(stream).toContainText("Live");
  await page.setViewportSize({ width: 375, height: 700 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
});

test("Chrome finds nothing stopping the app from being installed", async ({ baseURL }) => {
  // A default context is incognito, where nothing is installable.
  const context = await chromium.launchPersistentContext("");
  const page = await context.newPage();
  await page.goto(baseURL!);
  await page.evaluate(() => navigator.serviceWorker.ready);
  const devtools = await context.newCDPSession(page);

  const { installabilityErrors } = await devtools.send("Page.getInstallabilityErrors");
  const { errors } = await devtools.send("Page.getAppManifest");

  expect(installabilityErrors).toEqual([]);
  expect(errors).toEqual([]);
  await context.close();
});

test("a page load without a connection shows the offline page", async ({ page, context }) => {
  await page.goto("/");
  await page.waitForFunction(() => navigator.serviceWorker.controller);

  await context.setOffline(true);
  await page.reload();

  await expect(page.getByRole("heading", { name: "You're offline" })).toBeVisible();
});
