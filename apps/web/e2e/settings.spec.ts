import { chromium, expect, test } from "@playwright/test";

import { freshEmail, signIn } from "./sign-in";

test("settings is in the account menu and connects Telegram in one tap", async ({
  page,
  context,
}) => {
  const email = freshEmail();
  await signIn(page, email);
  await context.route("https://t.me/**", (route) => route.fulfill({ body: "the bot" }));

  await page.getByRole("button", { name: "Account" }).click();
  await page.getByRole("menuitem", { name: "Settings" }).click();
  await expect(page.getByRole("heading", { name: "Settings" })).toBeVisible();
  await expect(page.getByText(email)).toBeVisible();

  const opened = context.waitForEvent("page");
  await page.getByRole("button", { name: "Connect Telegram" }).click();
  await expect(await opened).toHaveURL(/^https:\/\/t\.me\/stakeout_e2e_bot\?start=.+/);

  await page.setViewportSize({ width: 375, height: 700 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
});

test("the service worker shows a pushed alert", async ({ baseURL }) => {
  // Notifications need the full browser and a context that isn't incognito.
  const context = await chromium.launchPersistentContext("", { channel: "chromium" });
  await context.grantPermissions(["notifications"], { origin: baseURL });
  const page = await context.newPage();
  const devtools = await context.newCDPSession(page);
  let registrationId = "";
  devtools.on("ServiceWorker.workerRegistrationUpdated", ({ registrations }) => {
    registrationId = registrations[0]?.registrationId ?? registrationId;
  });
  await devtools.send("ServiceWorker.enable");
  await page.goto(baseURL!);
  await page.evaluate(() => navigator.serviceWorker.ready);
  await expect.poll(() => registrationId).not.toBe("");

  const push = {
    origin: baseURL!,
    registrationId,
    data: JSON.stringify({ alert_id: "a", stream_id: "s", title: "Goal!", body: "Cup", url: null }),
  };
  // Delivered again until it takes: one sent while the worker is still activating is lost.
  await expect(async () => {
    await devtools.send("ServiceWorker.deliverPushMessage", push);
    const shown = await page.evaluate(async () => {
      const registration = await navigator.serviceWorker.ready;
      return (await registration.getNotifications()).map((n) => [n.title, n.body, n.tag]);
    });
    expect(shown).toEqual([["Goal!", "Cup", "a"]]);
  }).toPass();
  await context.close();
});
