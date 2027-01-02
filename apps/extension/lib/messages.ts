import type { Ended, Watch } from "./popup";
import type { Stream, TabState } from "./sites";

export type Message =
  // popup to background
  | { type: "stakeout:watch"; tabId: number; stream: Stream }
  | { type: "stakeout:stop" }
  | { type: "stakeout:quiet"; quiet: boolean }
  // popup and background to a tab's content script
  | { type: "stakeout:tab" }
  | { type: "stakeout:report"; report: boolean }
  // content script to the extension
  | { type: "stakeout:hello" }
  | { type: "stakeout:state"; state: TabState }
  // background to the offscreen document
  | {
      type: "stakeout:capture";
      mediaStreamId: string;
      streamId: string;
      stream: Stream;
      tabId: number;
      quiet: boolean;
    }
  | { type: "stakeout:end"; reason: string | null }
  | { type: "stakeout:volume"; quiet: boolean }
  // offscreen document to background
  | { type: "stakeout:token" }
  | { type: "stakeout:watching"; watch: Watch | null; ended?: Ended }
  | { type: "stakeout:offline" }
  | { type: "stakeout:idle" };
