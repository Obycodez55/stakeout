import { browser } from "wxt/browser";
import { defineBackground } from "wxt/utils/define-background";

import * as capture from "../lib/capture";
import { browserToken, handleWebMessage } from "../lib/connection";
import type { Message } from "../lib/messages";

export default defineBackground(() => {
  browser.runtime.onMessageExternal.addListener((message, sender, sendResponse) => {
    void handleWebMessage(message, sender.origin).then(sendResponse);
    return true;
  });

  // One at a time, or two updates could read the same stored state.
  let last: Promise<unknown> = Promise.resolve();
  const inTurn = (work: () => Promise<unknown>) => (last = last.then(work).catch(console.error));

  browser.runtime.onMessage.addListener((received, sender, sendResponse) => {
    const message = received as Message;
    // answered by a promise, so the sender's channel has to stay open
    const answer = (work: Promise<unknown>) => {
      void work.then(sendResponse);
      return true;
    };
    switch (message.type) {
      case "stakeout:watch":
        return answer(capture.watch(message.tabId, message.stream));
      case "stakeout:stop":
        return answer(capture.end(null));
      case "stakeout:quiet":
        return answer(capture.setQuiet(message.quiet));
      case "stakeout:token":
        return answer(browserToken());
      case "stakeout:hello":
        return answer(
          capture.stored().then(({ watch }) => ({ report: watch?.tabId === sender.tab?.id })),
        );
      case "stakeout:watching":
        void inTurn(() => capture.watching(message.watch, message.ended));
        return;
      case "stakeout:offline":
        void inTurn(() => capture.offline());
        return;
      case "stakeout:idle":
        void inTurn(() => capture.idle());
        return;
      default:
        return;
    }
  });

  browser.tabs.onRemoved.addListener((tabId) => {
    void capture.stored().then(({ watch }) => {
      if (watch?.tabId === tabId) return capture.end("tab_closed");
    });
  });
});
