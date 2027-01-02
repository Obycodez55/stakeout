// @vitest-environment jsdom
import { readFileSync } from "node:fs";

import { beforeEach, describe, expect, test } from "vitest";

import { createReader, LOADING_READS, type TabState } from "../lib/sites";
import { answerEdgeQuestions } from "../lib/sites/youtube";

const YOUTUBE = "https://www.youtube.com/watch?v=4t4AQ15yj1M";
const TWITCH = "https://www.twitch.tv/lofigirl";

interface Player {
  paused?: boolean;
  muted?: boolean;
  volume?: number;
  /** Seconds the video moved since the last read. */
  moved?: number;
}

function load(fixture: string): void {
  document.body.innerHTML = readFileSync(`${import.meta.dirname}/fixtures/${fixture}.html`, "utf8");
}

function play({ paused = false, muted = false, volume = 1, moved = 1 }: Player = {}): void {
  const video = document.querySelector("video")!;
  const time = video.currentTime + moved;
  Object.defineProperties(video, {
    paused: { configurable: true, value: paused },
    muted: { configurable: true, value: muted },
    volume: { configurable: true, value: volume },
    currentTime: { configurable: true, value: time },
  });
}

/** What the script in YouTube's own page writes when asked. */
function behind(seconds: number | null): void {
  youtubeBehind = seconds;
}

let youtubeBehind: number | null = 0;
document.addEventListener("stakeout:player", () => {
  const root = document.documentElement;
  if (youtubeBehind === null) root.removeAttribute("data-stakeout-behind");
  else root.setAttribute("data-stakeout-behind", String(youtubeBehind));
});

/** Reads until a page has had time to load. */
function settle(address: string): TabState {
  const read = createReader(document);
  let state = read(new URL(address));
  for (let i = 0; i < LOADING_READS; i++) {
    play();
    state = read(new URL(address));
  }
  return state;
}

/** Two reads a second apart, as the content script makes them. */
function watch(address: string, player: Player = {}): TabState {
  const read = createReader(document);
  play(player);
  read(new URL(address));
  play(player);
  return read(new URL(address));
}

beforeEach(() => {
  behind(0);
});

const youtube = {
  platform: "youtube",
  url: YOUTUBE,
  title: "lofi radio",
} as const;
const twitch = {
  platform: "twitch",
  url: TWITCH,
  title: "LofiGirl: beats to study to",
} as const;

describe("which stream the tab shows", () => {
  test("a playing YouTube live stream", () => {
    load("youtube-live");

    expect(watch(`${YOUTUBE}&t=5`)).toEqual({ status: "ready", stream: youtube });
  });

  test("a playing Twitch channel", () => {
    load("twitch-live");

    expect(watch(TWITCH)).toEqual({ status: "ready", stream: twitch });
  });

  test.each([
    "https://www.youtube.com/live/4t4AQ15yj1M?si=x",
    "https://www.youtube.com/@LofiGirl/live",
    "https://www.youtube.com/channel/UCSJ4gkVC6NrvII8umztf0Ow/live",
  ])("the YouTube address %s", (address) => {
    load("youtube-live");

    expect(watch(address)).toEqual({ status: "ready", stream: youtube });
  });

  test.each([
    "https://www.youtube.com/",
    "https://www.youtube.com/results?search_query=live",
    "https://www.youtube.com/@LofiGirl",
    "https://www.twitch.tv/",
    "https://www.twitch.tv/directory",
    "https://www.twitch.tv/lofigirl/about",
  ])("%s is no stream", (address) => {
    load(address.includes("twitch") ? "twitch-live" : "youtube-live");

    expect(watch(address)).toEqual({ status: "none" });
  });
});

describe("why a tab can't be used", () => {
  const pages = [
    ["YouTube", "youtube-live", YOUTUBE, youtube],
    ["Twitch", "twitch-live", TWITCH, twitch],
  ] as const;

  test.each(pages)("%s, paused", (_, fixture, address, stream) => {
    load(fixture);

    expect(watch(address, { paused: true, moved: 0 })).toEqual({
      status: "unusable",
      problem: "paused",
      stream,
    });
  });

  test.each(pages)("%s, playing but not moving", (_, fixture, address) => {
    load(fixture);

    expect(watch(address, { moved: 0 })).toMatchObject({ problem: "stalled" });
  });

  test.each(pages)("%s, muted", (_, fixture, address) => {
    load(fixture);

    expect(watch(address, { muted: true })).toMatchObject({ problem: "muted" });
    expect(watch(address, { volume: 0 })).toMatchObject({ problem: "muted" });
  });

  test("YouTube, showing an ad", () => {
    load("youtube-live");
    document.querySelector("#movie_player")!.classList.add("ad-showing");
    // The ad takes the live marker with it.
    document.querySelector(".ytp-time-display")!.classList.remove("ytp-live");

    expect(watch(YOUTUBE)).toEqual({ status: "unusable", problem: "ad", stream: youtube });
  });

  test.each(["video-ad-label", "video-ad-countdown"])("Twitch, showing %s", (marker) => {
    load("twitch-live");
    document.body.insertAdjacentHTML("beforeend", `<span data-a-target="${marker}">Ad</span>`);

    expect(watch(TWITCH)).toMatchObject({ problem: "ad" });
  });

  test("YouTube, rewound more than a minute behind live", () => {
    load("youtube-live");

    behind(61);
    expect(watch(YOUTUBE)).toMatchObject({ problem: "behind" });
    behind(60);
    expect(watch(YOUTUBE)).toMatchObject({ status: "ready" });
  });

  test("YouTube, when the player can't say how far behind it is", () => {
    load("youtube-live");
    behind(null);

    expect(watch(YOUTUBE)).toMatchObject({ problem: "unreadable" });
  });

  test("YouTube, a video that isn't live", () => {
    load("youtube-live");
    document.querySelector(".ytp-time-display")!.classList.remove("ytp-live");

    expect(watch(YOUTUBE)).toMatchObject({ status: "checking" });
    expect(settle(YOUTUBE)).toMatchObject({ problem: "not_live" });
  });

  test("Twitch, an offline channel playing something else", () => {
    load("twitch-offline");

    expect(settle(TWITCH)).toEqual({
      status: "unusable",
      problem: "not_live",
      stream: { platform: "twitch", url: TWITCH, title: "LofiGirl" },
    });
  });

  test.each([
    "https://www.twitch.tv/videos/2000000000",
    "https://www.twitch.tv/lofigirl/video/2000000000",
    "https://www.twitch.tv/lofigirl/clip/SomeClip",
  ])("Twitch, the recording %s", (address) => {
    load("twitch-live");

    expect(watch(address)).toEqual({ status: "unusable", problem: "recording" });
  });
});

describe("as the tab changes", () => {
  test("a first look can't yet tell whether the video is moving", () => {
    load("twitch-live");
    play();

    expect(createReader(document)(new URL(TWITCH))).toEqual({
      status: "checking",
      stream: twitch,
    });
  });

  test("another stream in the same tab starts again", () => {
    load("twitch-live");
    const read = createReader(document);
    play();
    read(new URL(TWITCH));
    play();
    expect(read(new URL(TWITCH))).toMatchObject({ status: "ready" });

    document.querySelector("h1")!.textContent = "Monstercat";
    play();

    expect(read(new URL("https://www.twitch.tv/Monstercat"))).toEqual({
      status: "checking",
      stream: {
        platform: "twitch",
        url: "https://www.twitch.tv/monstercat",
        title: "Monstercat: beats to study to",
      },
    });
  });

  test("a page whose player hasn't appeared is still being checked", () => {
    load("youtube-live");
    document.querySelector("video")!.remove();

    expect(createReader(document)(new URL(YOUTUBE))).toMatchObject({ status: "checking" });
  });
});

test("the script in YouTube's page says how far behind the player is", () => {
  const page = document.implementation.createHTMLDocument();
  page.body.innerHTML = '<div id="movie_player"></div>';
  answerEdgeQuestions(page);
  const ask = () => {
    page.dispatchEvent(new Event("stakeout:player"));
    return page.documentElement.getAttribute("data-stakeout-behind");
  };

  expect(ask()).toBeNull();

  Object.assign(page.querySelector("#movie_player")!, {
    getProgressState: () => ({ current: 5064919, seekableEnd: 5065015 }),
  });
  expect(ask()).toBe("96");
});
