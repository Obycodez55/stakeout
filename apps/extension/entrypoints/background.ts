import { browser } from "wxt/browser";
import { defineBackground } from "wxt/utils/define-background";

import { handleWebMessage } from "../lib/connection";

export default defineBackground(() => {
  browser.runtime.onMessageExternal.addListener((message, sender, sendResponse) => {
    void handleWebMessage(message, sender.origin).then(sendResponse);
    return true;
  });
});
