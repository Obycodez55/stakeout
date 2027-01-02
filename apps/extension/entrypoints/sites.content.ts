import { browser } from "wxt/browser";
import { defineContentScript } from "wxt/utils/define-content-script";

import { createReader } from "../lib/sites";

export default defineContentScript({
  matches: ["https://www.youtube.com/*", "https://www.twitch.tv/*"],
  main(ctx) {
    const read = createReader(document);
    // Both sites change page without a reload, so the address is read every time.
    const look = () => read(new URL(location.href));
    let state = look();
    ctx.setInterval(() => (state = look()), 1000);
    browser.runtime.onMessage.addListener((message, _, sendResponse) => {
      if ((message as { type?: unknown } | null)?.type === "stakeout:tab") sendResponse(state);
    });
  },
});
