import type { FollowResult } from "./connection";
import type { Problem, Status } from "./rules";
import type { Stream, TabState } from "./sites";

const SITES = { youtube: "YouTube", twitch: "Twitch" };

const FIX: Record<Problem, string> = {
  not_live: "This isn't live right now. Open a stream that's live.",
  recording: "This is a recording. Open the channel's live page.",
  ad: "An ad is playing. Wait for it to end.",
  paused: "Paused. Press play and go back to live.",
  stalled: "The player isn't moving. Wait for it to load, or reload the tab.",
  behind: "You're behind the live stream. Go back to live.",
  muted: "The player is muted. Unmute it.",
  unreadable: "Stakeout can't read this player. Reload the tab.",
  checking: "Checking the player…",
  moved: "The tab isn't showing this stream. Go back to it.",
};

const OFF = "Stakeout has turned browser capture off.";

const STOPPED: Record<string, string> = {
  tab_closed: "The tab was closed.",
  capture_ended: "Chrome stopped capturing the tab.",
  paused: "The player was paused for more than a minute.",
  moved: "The tab stopped showing the stream.",
  not_live: "The stream isn't live any more.",
  disconnected: "This browser was disconnected from Stakeout.",
  connected_again: "This browser opened another connection to Stakeout.",
  already_watched: "Stakeout is already watching this stream.",
  replaced: "Something else is watching this stream now.",
  capture_disabled: OFF,
  kill_switch: OFF,
  not_following: "You no longer follow this stream.",
  stream_ended: "The stream has ended.",
};

export const OFFLINE = "The browser is offline. Sound more than a minute old is lost.";

export const stopMessage = (reason: string) =>
  STOPPED[reason] ?? "Stakeout stopped taking this browser's sound.";

/** What this browser is capturing. */
export interface Watch {
  tabId: number;
  stream: Stream;
  status: Status;
}

export interface Ended {
  url: string;
  reason: string;
}

export interface PopupView {
  stream: string;
  message: string;
  /** The label of the button that starts capture in this tab, where there is one. */
  watch: string | null;
  capturing: boolean;
}

interface Shown {
  /** Null where no content script answers. */
  tab: TabState | null;
  tabId: number;
  watch?: Watch | null;
  result?: FollowResult;
  ended?: Ended | null;
}

const name = (stream: Stream) => `${stream.title} · ${SITES[stream.platform]}`;

function said(status: Status): string {
  if (status.phase === "starting") return "Starting…";
  if (status.phase === "reconnecting") return "Reconnecting…";
  if (status.phase !== "unusable")
    return "Your browser is watching for everyone following this stream.";
  if (status.problem === "checking") return FIX.checking;
  return `${FIX[status.problem]} Nothing is being sent.`;
}

export function popupView({ tab, tabId, watch, result, ended }: Shown): PopupView {
  const offered = tab?.status === "ready" ? tab.stream : null;
  if (watch) {
    const here = watch.tabId === tabId;
    const switching = offered && offered.url !== watch.stream.url;
    const refused = offered && result?.url === offered.url ? result.refused : undefined;
    const message =
      switching && !here ? "Your browser is watching this in another tab." : said(watch.status);
    return {
      stream: name(watch.stream),
      message: [refused, message].filter(Boolean).join(" "),
      watch: switching ? "Switch to this tab's stream" : null,
      capturing: true,
    };
  }

  const nothing = (message: string) => ({
    stream: "",
    message,
    watch: null,
    capturing: false,
  });
  if (tab === null)
    return nothing("Open a live stream on YouTube or Twitch. If this tab is one, reload it.");
  if (tab.status === "none") return nothing("Open a live stream on YouTube or Twitch.");
  if (tab.status === "unusable" && !tab.stream) return nothing(FIX[tab.problem]);

  const stream = tab.stream!;
  const state =
    tab.status === "checking" ? FIX.checking : tab.status === "unusable" ? FIX[tab.problem] : "";
  const refused = result?.url === stream.url ? result.refused : undefined;
  const stopped =
    ended?.url === stream.url ? `Stopped watching. ${stopMessage(ended.reason)}` : undefined;
  return {
    stream: name(stream),
    message: [refused ?? stopped, state].filter(Boolean).join(" "),
    watch: tab.status === "ready" ? "Watch this for me" : null,
    capturing: false,
  };
}

export function badge(status: Status | null): { text: string; colour: string } {
  if (status === null) return { text: "", colour: "#666666" };
  if (status.phase === "watching") return { text: "ON", colour: "#1a7f37" };
  if (status.phase === "unusable") return { text: "!", colour: "#b35900" };
  return { text: "…", colour: "#666666" };
}
