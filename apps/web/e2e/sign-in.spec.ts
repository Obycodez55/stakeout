import { expect, test, type Page } from "@playwright/test";

import { signInLink } from "./mailpit";

const freshEmail = () => `e2e-${crypto.randomUUID()}@example.com`;

async function signIn(page: Page, email: string) {
  await page.goto("/signin");
  await page.getByLabel("Email").fill(email);
  await page.getByRole("button", { name: "Email me a link" }).click();
  await expect(page.getByRole("heading", { name: "Check your inbox" })).toBeVisible();
  const link = await signInLink(page.request, email);
  await page.goto(link);
  return link;
}

test("signs in by magic link and reaches the API with a minted token", async ({ page }) => {
  const email = freshEmail();
  const me = page.waitForResponse((r) => r.url().endsWith("/v1/me"));

  await signIn(page, email);

  await expect(page.getByText(`Signed in as ${email}`)).toBeVisible();
  await expect(page.getByText(`Connected as ${email}`)).toBeVisible();
  const request = (await me).request();
  expect(await request.headerValue("authorization")).toMatch(/^Bearer \S+$/);
});

test("replaces the token before it expires without reloading", async ({ page }) => {
  await page.clock.install();
  let tokenRequests = 0;
  page.on("request", (r) => {
    if (new URL(r.url()).pathname === "/api/token") tokenRequests += 1;
  });
  const email = freshEmail();
  await signIn(page, email);
  await expect(page.getByText(`Connected as ${email}`)).toBeVisible();
  await page.evaluate(() => Object.assign(window, { sameDocument: true }));
  const before = tokenRequests;
  const check = () =>
    Promise.all([
      page.waitForResponse((r) => r.url().endsWith("/v1/me") && r.request().method() === "GET"),
      page.evaluate(() => window.dispatchEvent(new Event("focus"))),
    ]);

  await check();
  expect(tokenRequests).toBe(before);

  await page.clock.fastForward("09:01");
  const [response] = await check();

  expect(response.status()).toBe(200);
  expect(tokenRequests).toBe(before + 1);
  expect(await page.evaluate(() => "sameDocument" in window)).toBe(true);
});

test("a used link doesn't sign anyone in again, and signing out ends the session", async ({
  page,
}) => {
  const email = freshEmail();
  const link = await signIn(page, email);
  await expect(page.getByText(`Signed in as ${email}`)).toBeVisible();

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in to Stakeout" })).toBeVisible();
  expect((await page.request.get("/api/token")).status()).toBe(401);

  await page.goto(link);
  await expect(page.getByRole("alert").filter({ hasText: "already used" })).toBeVisible();
});
