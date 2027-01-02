import { twitch } from "./twitch";
import type { Problem, TabState } from "./types";
import { youtube } from "./youtube";

export type { Problem, Stream, TabState } from "./types";

// A loading page has its player before its live marker, on Twitch by several seconds.
export const LOADING_READS = 10;

/** Reads the tab's state; call it once a second, as it compares each read with the last. */
export function createReader(document: Document): (address: URL) => TabState {
  let last: { url: string; video: HTMLVideoElement; time: number } | null = null;
  let unmarked = { url: "", reads: 0 };

  return (address) => {
    const page = youtube(document, address) ?? twitch(document, address);
    if (page === null) return { status: "none" };
    if (page === "recording") return { status: "unusable", problem: "recording" };

    const { stream, video } = page;
    const checking = { status: "checking", stream } as const;
    const unusable = (problem: Problem) => ({ status: "unusable", problem, stream }) as const;

    unmarked = {
      url: stream.url,
      reads: page.live ? 0 : unmarked.url === stream.url ? unmarked.reads + 1 : 1,
    };
    const moved =
      video && last?.url === stream.url && last.video === video
        ? video.currentTime > last.time
        : null;
    last = video && { url: stream.url, video, time: video.currentTime };

    if (page.ad) return unusable("ad");
    if (!page.live) return unmarked.reads < LOADING_READS ? checking : unusable("not_live");
    if (!video) return checking;
    if (video.paused) return unusable("paused");
    if (moved === false) return unusable("stalled");
    const edge = page.edge();
    if (edge) return unusable(edge);
    if (video.muted || video.volume === 0) return unusable("muted");
    return moved === null ? checking : { status: "ready", stream };
  };
}
