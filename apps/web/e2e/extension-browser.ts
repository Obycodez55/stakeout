import { fileURLToPath } from "node:url";

import { chromium, expect, test as base, type BrowserContext, type Page } from "@playwright/test";

import { EXTENSION_ID } from "../lib/extension";

const built = fileURLToPath(new URL("../../extension/.output/chrome-mv3-e2e", import.meta.url));

/** A Chrome with a fresh profile and only the built extension. */
export const test = base.extend<{ context: BrowserContext }>({
  context: async ({ baseURL }, provide) => {
    const context = await chromium.launchPersistentContext("", {
      channel: "chromium",
      // A muted Chrome hands a tab capture silence, so it plays to no device instead.
      ignoreDefaultArgs: ["--mute-audio"],
      baseURL,
      args: [
        `--disable-extensions-except=${built}`,
        `--load-extension=${built}`,
        // Chrome lets a tab be captured only after a click on the toolbar, which a test can't make.
        `--allowlisted-extension-id=${EXTENSION_ID}`,
        "--autoplay-policy=no-user-gesture-required",
        "--disable-audio-output",
      ],
    });
    await provide(context);
    await context.close();
  },
});

export async function popup(context: BrowserContext) {
  const page = await context.newPage();
  await page.goto(`chrome-extension://${EXTENSION_ID}/popup.html`);
  return page;
}

export async function pressConnect(context: BrowserContext): Promise<Page> {
  const toolbar = await popup(context);
  const opened = context.waitForEvent("page");
  await toolbar.getByRole("button", { name: "Connect" }).click();
  const page = await opened;
  await toolbar.close();
  return page;
}

export async function expectPopup(context: BrowserContext, text: string) {
  const toolbar = await popup(context);
  await expect(toolbar.getByRole("status")).toHaveText(text);
  await toolbar.close();
}
