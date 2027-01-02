import { browser } from "wxt/browser";
import { defineContentScript } from "wxt/utils/define-content-script";

import type { Message } from "../lib/messages";
import { createReader } from "../lib/sites";

export default defineContentScript({
  matches: ["https://www.youtube.com/*", "https://www.twitch.tv/*"],
  main(ctx) {
    const read = createReader(document);
    // Both sites change page without a reload, so the address is read every time.
    const look = () => read(new URL(location.href));
    let state = look();
    // on only while this tab is captured, or every tab would keep waking the background worker
    let reporting = false;
    const send = (message: Message) => browser.runtime.sendMessage(message).catch(() => null);
    ctx.setInterval(() => {
      state = look();
      if (reporting) void send({ type: "stakeout:state", state });
    }, 1000);
    browser.runtime.onMessage.addListener((received, _, sendResponse) => {
      const message = received as Message;
      if (message.type === "stakeout:tab") sendResponse(state);
      if (message.type === "stakeout:report") reporting = message.report;
    });
    // a captured tab that reloads has to be told again
    void send({ type: "stakeout:hello" }).then((answer) => {
      reporting ||= !!(answer as { report?: boolean } | null)?.report;
    });
  },
});
