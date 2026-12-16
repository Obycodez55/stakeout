import { expect, type Page } from "@playwright/test";

import { signInLink } from "./mailpit";

export const freshEmail = () => `e2e-${crypto.randomUUID()}@example.com`;

export async function signIn(page: Page, email: string) {
  await page.goto("/signin");
  await page.getByLabel("Email").fill(email);
  await page.getByRole("button", { name: "Email me a link" }).click();
  await expect(page.getByRole("heading", { name: "Check your inbox" })).toBeVisible();
  const link = await signInLink(page.request, email);
  await page.goto(link);
  return link;
}
