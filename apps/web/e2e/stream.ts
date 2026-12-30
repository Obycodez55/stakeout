import { execFileSync } from "node:child_process";

import { expect, type Page } from "@playwright/test";

import { env } from "../playwright.config";

/** Runs one of the seeding scripts here against the stack under test. */
export function seed(
  script: "moments.py" | "hype.py" | "alerts.py",
  streamId: string,
  rows: unknown[],
) {
  execFileSync("uv", ["run", "python", `apps/web/e2e/${script}`, streamId, JSON.stringify(rows)], {
    cwd: "../..",
    env: { ...process.env, ...env },
    stdio: ["ignore", "ignore", "inherit"],
  });
}

export const moment = (
  title: string,
  start: number,
  fields: { id?: string; end?: number } = {},
) => ({
  id: crypto.randomUUID(),
  title,
  start,
  end: start + 5,
  publish: false,
  ...fields,
});

export async function followStream(page: Page): Promise<string> {
  const { token } = await (await page.request.get("/api/token")).json();
  const followed = await page.request.post(`${env.NEXT_PUBLIC_API_URL}/v1/follows`, {
    headers: { Authorization: `Bearer ${token}` },
    data: { url: `https://example.com/${crypto.randomUUID()}.m3u8` },
  });
  expect(followed.status()).toBe(201);
  return (await followed.json()).stream.id;
}

export const card = (page: Page, title: string) =>
  page
    .getByRole("article")
    .filter({ has: page.getByRole("heading", { name: title, exact: true }) });
