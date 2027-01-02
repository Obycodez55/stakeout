export type Problem =
  "not_live" | "recording" | "ad" | "paused" | "stalled" | "behind" | "muted" | "unreadable";

export interface Stream {
  platform: "youtube" | "twitch";
  url: string;
  title: string;
}

export type TabState =
  | { status: "none" }
  | { status: "checking"; stream: Stream }
  | { status: "ready"; stream: Stream }
  /** `stream` is missing where the address doesn't name one, as on a recording. */
  | { status: "unusable"; problem: Problem; stream?: Stream };

/** What one site's page shows right now. */
export interface Page {
  stream: Stream;
  video: HTMLVideoElement | null;
  ad: boolean;
  live: boolean;
  edge: () => "behind" | "unreadable" | null;
}

export type Site = (document: Document, address: URL) => Page | "recording" | null;
