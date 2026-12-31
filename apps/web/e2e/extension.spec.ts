import { fileURLToPath } from "node:url";

import { chromium, expect, test as base, type BrowserContext, type Page } from "@playwright/test";

import { EXTENSION_ID } from "../lib/extension";
import { signInLink } from "./mailpit";
import { freshEmail, signIn } from "./sign-in";

const built = fileURLToPath(new URL("../../extension/.output/chrome-mv3-e2e", import.meta.url));

/** A Chrome with a fresh profile and only the built extension. */
const test = base.extend<{ context: BrowserContext }>({
  context: async ({ baseURL }, provide) => {
    const context = await chromium.launchPersistentContext("", {
      channel: "chromium",
      baseURL,
      args: [`--disable-extensions-except=${built}`, `--load-extension=${built}`],
    });
    await provide(context);
    await context.close();
  },
});

async function popup(context: BrowserContext) {
  const page = await context.newPage();
  await page.goto(`chrome-extension://${EXTENSION_ID}/popup.html`);
  return page;
}

async function pressConnect(context: BrowserContext): Promise<Page> {
  const toolbar = await popup(context);
  const opened = context.waitForEvent("page");
  await toolbar.getByRole("button", { name: "Connect" }).click();
  const page = await opened;
  await toolbar.close();
  return page;
}

async function expectPopup(context: BrowserContext, text: string) {
  const toolbar = await popup(context);
  await expect(toolbar.getByRole("status")).toHaveText(text);
  await toolbar.close();
}

const DISCONNECTED = "This browser isn't connected to Stakeout.";

test("connects in one click and stops once disconnected in Settings", async ({ context }) => {
  const email = freshEmail();
  const web = await context.newPage();
  await signIn(web, email);
  await expectPopup(context, DISCONNECTED);

  const connect = await pressConnect(context);
  await expect(connect.getByText(email)).toBeVisible();
  await connect.getByRole("button", { name: "Connect this browser" }).click();
  await expect(connect.getByRole("status")).toHaveText("Connected. You can close this tab.");
  await expectPopup(context, `Connected as ${email}`);

  await web.goto("/settings");
  await web.getByRole("button", { name: /^Disconnect Chrome/ }).click();
  await expect(web.getByText("No browsers are connected.")).toBeVisible();

  const toolbar = await popup(context);
  await expect(toolbar.getByRole("status")).toHaveText(DISCONNECTED);
  await expect(toolbar.getByRole("button", { name: "Connect" })).toBeVisible();
});

test("signing in on the way to connecting keeps the connection going", async ({ context }) => {
  const email = freshEmail();

  const connect = await pressConnect(context);
  await expect(connect).toHaveURL(/\/signin\?next=\/extension\/connect/);
  await connect.getByLabel("Email").fill(email);
  await connect.getByRole("button", { name: "Email me a link" }).click();
  await expect(connect.getByRole("heading", { name: "Check your inbox" })).toBeVisible();

  // An email's link opens in a tab of its own.
  const mail = await context.newPage();
  await mail.goto(await signInLink(mail.request, email));
  await expect(mail).toHaveURL(/\/extension\/connect$/);
  await mail.getByRole("button", { name: "Connect this browser" }).click();
  await expect(mail.getByRole("status")).toHaveText("Connected. You can close this tab.");
  await expectPopup(context, `Connected as ${email}`);
});
