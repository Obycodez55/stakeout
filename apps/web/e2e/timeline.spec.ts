import { execFileSync } from "node:child_process";

import { expect, test, type Locator, type Page } from "@playwright/test";

import { env } from "../playwright.config";
import { freshEmail, signIn } from "./sign-in";

const apiUrl = env.NEXT_PUBLIC_API_URL;

const moment = (title: string, start: number, fields: { id?: string; end?: number } = {}) => ({
  id: crypto.randomUUID(),
  title,
  start,
  end: start + 5,
  publish: false,
  ...fields,
});

function store(streamId: string, ...moments: ReturnType<typeof moment>[]) {
  execFileSync(
    "uv",
    ["run", "python", "apps/web/e2e/moments.py", streamId, JSON.stringify(moments)],
    {
      cwd: "../..",
      env: { ...process.env, ...env },
      stdio: ["ignore", "ignore", "inherit"],
    },
  );
}

const announce = (streamId: string, ...moments: ReturnType<typeof moment>[]) =>
  store(streamId, ...moments.map((m) => ({ ...m, publish: true })));

async function followStream(page: Page): Promise<string> {
  const { token } = await (await page.request.get("/api/token")).json();
  const followed = await page.request.post(`${apiUrl}/v1/follows`, {
    headers: { Authorization: `Bearer ${token}` },
    data: { url: `https://example.com/${crypto.randomUUID()}.m3u8` },
  });
  expect(followed.status()).toBe(201);
  return (await followed.json()).stream.id;
}

const card = (page: Page, title: string) =>
  page
    .getByRole("article")
    .filter({ has: page.getByRole("heading", { name: title, exact: true }) });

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

test("a vote survives a reload, changes, clears and stays private", async ({ page, browser }) => {
  await signIn(page, freshEmail());
  await expect(page.getByRole("button", { name: "Account" })).toBeVisible();
  const streamId = await followStream(page);
  store(streamId, moment("Rate me", 100));
  await page.goto(`/streams/${streamId}`);
  const up = (on: Page) => card(on, "Rate me").getByRole("button", { name: "Good moment" });
  const down = (on: Page) => card(on, "Rate me").getByRole("button", { name: "Bad moment" });
  async function tap(button: Locator) {
    const stored = page.waitForResponse(
      (r) => r.url().endsWith("/feedback") && r.request().method() === "POST",
    );
    await button.click();
    expect((await stored).status()).toBe(200);
  }
  async function expectAfterReload(liked: boolean, disliked: boolean) {
    await page.reload();
    await expect(up(page)).toHaveAttribute("aria-pressed", String(liked));
    await expect(down(page)).toHaveAttribute("aria-pressed", String(disliked));
  }

  await tap(up(page));
  await expectAfterReload(true, false);

  const context = await browser.newContext();
  const other = await context.newPage();
  await signIn(other, freshEmail());
  await expect(other.getByRole("button", { name: "Account" })).toBeVisible();
  await other.goto(`/streams/${streamId}`);
  await expect(up(other)).toHaveAttribute("aria-pressed", "false");
  await expect(down(other)).toHaveAttribute("aria-pressed", "false");
  await context.close();

  await tap(down(page));
  await expectAfterReload(false, true);
  await tap(down(page));
  await expectAfterReload(false, false);
});
