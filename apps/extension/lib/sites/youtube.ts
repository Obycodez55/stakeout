import type { Site } from "./types";

const VIDEO_ID = /^[\w-]{11}$/;
const CHANNEL_LIVE = /^\/(@[^/]+|channel\/UC[\w-]{22})\/live\/?$/;
const ASK = "stakeout:player";
const BEHIND = "data-stakeout-behind";
const LIVE_EDGE_SECONDS = 60;

function videoId(document: Document, address: URL): string | null {
  let id: string | null | undefined;
  if (address.pathname === "/watch") id = address.searchParams.get("v");
  else if (address.pathname.startsWith("/live/")) id = address.pathname.split("/")[2];
  // The address of a channel's live page doesn't name the video.
  else if (CHANNEL_LIVE.test(address.pathname))
    id = document.querySelector("ytd-watch-flexy[video-id]")?.getAttribute("video-id");
  return id && VIDEO_ID.test(id) ? id : null;
}

// The video element's seekable range runs about an hour past the live edge, so only the
// player's own figures show how far behind it is, and only the page's own scripts see them.
function edge(document: Document): "behind" | "unreadable" | null {
  const root = document.documentElement;
  root.removeAttribute(BEHIND);
  document.dispatchEvent(new Event(ASK));
  const behind = root.getAttribute(BEHIND);
  if (behind === null) return "unreadable";
  return Number(behind) > LIVE_EDGE_SECONDS ? "behind" : null;
}

interface PlayerElement extends Element {
  getProgressState?: () => { current: number; seekableEnd: number };
}

/** Runs in YouTube's own page and answers {@link edge} before its event returns. */
export function answerEdgeQuestions(document: Document): void {
  document.addEventListener(ASK, () => {
    const player = document.querySelector<PlayerElement>("#movie_player");
    const state = player?.getProgressState?.();
    const behind = state && state.seekableEnd - state.current;
    if (Number.isFinite(behind)) document.documentElement.setAttribute(BEHIND, String(behind));
  });
}

export const youtube: Site = (document, address) => {
  if (address.hostname !== "www.youtube.com") return null;
  const id = videoId(document, address);
  if (!id) return null;
  const player = document.querySelector("#movie_player");
  const title =
    document.querySelector("ytd-watch-metadata h1")?.textContent?.trim() ||
    document.title.replace(/ - YouTube$/, "");
  return {
    stream: { platform: "youtube", url: `https://www.youtube.com/watch?v=${id}`, title },
    video: player?.querySelector<HTMLVideoElement>("video.html5-main-video") ?? null,
    ad: player?.classList.contains("ad-showing") ?? false,
    live: !!player?.querySelector(".ytp-time-display.ytp-live"),
    edge: () => edge(document),
  };
};
