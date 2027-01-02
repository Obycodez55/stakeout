import { defineContentScript } from "wxt/utils/define-content-script";

import { answerEdgeQuestions } from "../lib/sites/youtube";

export default defineContentScript({
  matches: ["https://www.youtube.com/*"],
  world: "MAIN",
  main: () => answerEdgeQuestions(document),
});
