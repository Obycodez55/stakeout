import type { FollowResult } from "./connection";
import type { Problem, TabState } from "./sites";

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
};

export interface PopupView {
  stream: string;
  message: string;
  watch: boolean;
}

/** What the popup says about the tab; `tab` is null where no content script answers. */
export function popupView(tab: TabState | null, result?: FollowResult): PopupView {
  const nothing = (message: string) => ({ stream: "", message, watch: false });
  if (tab === null)
    return nothing("Open a live stream on YouTube or Twitch. If this tab is one, reload it.");
  if (tab.status === "none") return nothing("Open a live stream on YouTube or Twitch.");
  if (tab.status === "unusable" && !tab.stream) return nothing(FIX[tab.problem]);

  const { title, platform, url } = tab.stream!;
  const stream = `${title} · ${SITES[platform]}`;
  const own = result?.url === url ? result : undefined;
  const state =
    tab.status === "checking"
      ? "Checking the player…"
      : tab.status === "unusable"
        ? FIX[tab.problem]
        : "";
  if (own && !own.refused)
    return { stream, message: `You're following this stream. ${state}`.trim(), watch: false };
  return {
    stream,
    message: [own?.refused, state].filter(Boolean).join(" "),
    watch: tab.status === "ready",
  };
}
