import { expect, test, type Page } from "@playwright/test";

import { freshEmail, signIn } from "./sign-in";

const followsResponse = (page: Page) =>
  page.waitForResponse((r) => r.url().endsWith("/v1/follows") && r.request().method() === "GET");

async function expectSignedIn(page: Page, email: string) {
  await page.getByRole("button", { name: "Account" }).click();
  await expect(page.getByRole("menu")).toContainText(email);
  await page.keyboard.press("Escape");
}

test("signs in by magic link and reaches the API with a minted token", async ({ page }) => {
  const email = freshEmail();
  const follows = followsResponse(page);

  await signIn(page, email);

  await expectSignedIn(page, email);
  const response = await follows;
  expect(response.status()).toBe(200);
  expect(await response.request().headerValue("authorization")).toMatch(/^Bearer \S+$/);
});

test("replaces the token before it expires without reloading", async ({ page }) => {
  await page.clock.install();
  let tokenRequests = 0;
  page.on("request", (r) => {
    if (new URL(r.url()).pathname === "/api/token") tokenRequests += 1;
  });
  const loaded = followsResponse(page);
  await signIn(page, freshEmail());
  await loaded;
  await page.evaluate(() => Object.assign(window, { sameDocument: true }));
  const before = tokenRequests;
  const comeBack = () =>
    Promise.all([
      followsResponse(page),
      page.evaluate(() => window.dispatchEvent(new Event("visibilitychange"))),
    ]);

  await comeBack();
  expect(tokenRequests).toBe(before);

  await page.clock.fastForward("09:01");
  const [response] = await comeBack();

  expect(response.status()).toBe(200);
  expect(tokenRequests).toBe(before + 1);
  expect(await page.evaluate(() => "sameDocument" in window)).toBe(true);
});

test("a used link doesn't sign anyone in again, and signing out ends the session", async ({
  page,
}) => {
  const email = freshEmail();
  const link = await signIn(page, email);
  await expectSignedIn(page, email);

  await page.getByRole("button", { name: "Account" }).click();
  await page.getByRole("menuitem", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in to Stakeout" })).toBeVisible();
  expect((await page.request.get("/api/token")).status()).toBe(401);

  await page.goto(link);
  await expect(page.getByRole("alert").filter({ hasText: "already used" })).toBeVisible();
});
