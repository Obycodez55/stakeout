import { describe, expect, test } from "vitest";

import { badge, popupView, stopMessage, type Watch } from "../lib/popup";
import type { Status } from "../lib/rules";
import type { Problem, Stream, TabState } from "../lib/sites";

const stream: Stream = {
  platform: "twitch",
  url: "https://www.twitch.tv/lofigirl",
  title: "LofiGirl: beats",
};
const ready: TabState = { status: "ready", stream };
const unusable = (problem: Problem): TabState => ({ status: "unusable", problem, stream });

const watch = (status: Status, tabId = 1): Watch => ({ tabId, stream, status });
const other: TabState = {
  status: "ready",
  stream: {
    platform: "youtube",
    url: "https://www.youtube.com/watch?v=abcdefghijk",
    title: "News",
  },
};

describe("before this browser captures anything", () => {
  test("a usable live tab shows the stream and offers to watch it", () => {
    expect(popupView({ tab: ready, tabId: 1 })).toEqual({
      stream: "LofiGirl: beats · Twitch",
      message: "",
      watch: "Watch this for me",
      capturing: false,
    });
  });

  test.each([
    ["paused", "Paused. Press play and go back to live."],
    ["behind", "You're behind the live stream. Go back to live."],
    ["muted", "The player is muted. Unmute it."],
    ["ad", "An ad is playing. Wait for it to end."],
    ["stalled", "The player isn't moving. Wait for it to load, or reload the tab."],
    ["not_live", "This isn't live right now. Open a stream that's live."],
    ["unreadable", "Stakeout can't read this player. Reload the tab."],
  ] as const)("a %s tab says what to fix and offers nothing", (problem, message) => {
    expect(popupView({ tab: unusable(problem), tabId: 1 })).toMatchObject({
      message,
      watch: null,
    });
  });

  test.each([
    ["a recording", { status: "unusable", problem: "recording" }, /^This is a recording\./],
    ["another page of the site", { status: "none" }, /^Open a live stream on YouTube or Twitch\.$/],
    ["a tab with no reader", null, /If this tab is one, reload it\.$/],
  ] as const)("%s names no stream", (_, tab, message) => {
    const view = popupView({ tab, tabId: 1 });

    expect(view).toMatchObject({ stream: "", watch: null });
    expect(view.message).toMatch(message);
  });

  test("while the player is being checked there's nothing to press", () => {
    expect(popupView({ tab: { status: "checking", stream }, tabId: 1 })).toMatchObject({
      message: "Checking the player…",
      watch: null,
    });
  });

  test("a refusal shows its reason and can be tried again", () => {
    const refused = { url: stream.url, refused: "Capture is turned off." };

    expect(popupView({ tab: ready, tabId: 1, result: refused })).toMatchObject({
      message: "Capture is turned off.",
      watch: "Watch this for me",
    });
    expect(popupView({ tab: other, tabId: 1, result: refused }).message).toBe("");
  });

  test("why capture last stopped is shown until it starts again", () => {
    const ended = { url: stream.url, reason: "paused" };

    expect(popupView({ tab: ready, tabId: 1, ended }).message).toBe(
      "Stopped watching. The player was paused for more than a minute.",
    );
  });
});

describe("while capturing", () => {
  test.each<[Status, string]>([
    [{ phase: "starting" }, "Starting…"],
    [{ phase: "watching" }, "Your browser is watching for everyone following this stream."],
    [{ phase: "reconnecting" }, "Reconnecting…"],
    [
      { phase: "unusable", problem: "paused" },
      "Paused. Press play and go back to live. Nothing is being sent.",
    ],
    [
      { phase: "unusable", problem: "moved" },
      "The tab isn't showing this stream. Go back to it. Nothing is being sent.",
    ],
  ])("%j is said in the captured tab", (status, message) => {
    expect(popupView({ tab: ready, tabId: 1, watch: watch(status) })).toEqual({
      stream: "LofiGirl: beats · Twitch",
      message,
      watch: null,
      capturing: true,
    });
  });

  test("another stream in another tab can be switched to", () => {
    const view = popupView({ tab: other, tabId: 2, watch: watch({ phase: "watching" }) });

    expect(view).toEqual({
      stream: "LofiGirl: beats · Twitch",
      message: "Your browser is watching this in another tab.",
      watch: "Switch to this tab's stream",
      capturing: true,
    });
  });

  test("from any other tab it only says what is going on", () => {
    const view = popupView({ tab: null, tabId: 2, watch: watch({ phase: "reconnecting" }) });

    expect(view).toMatchObject({ message: "Reconnecting…", watch: null, capturing: true });
  });

  test.each<[Status, string]>([
    [{ phase: "watching" }, "ON"],
    [{ phase: "starting" }, "…"],
    [{ phase: "reconnecting" }, "…"],
    [{ phase: "unusable", problem: "ad" }, "!"],
  ])("the badge for %j is %s", (status, text) => {
    expect(badge(status).text).toBe(text);
  });

  test("with nothing captured there is no badge", () => {
    expect(badge(null).text).toBe("");
  });
});

test.each([
  ["tab_closed", "The tab was closed."],
  ["paused", "The player was paused for more than a minute."],
  ["kill_switch", "Stakeout has turned browser capture off."],
  ["already_watched", "Stakeout is already watching this stream."],
  ["something_new", "Stakeout stopped taking this browser's sound."],
])("a capture that stopped by itself, %s, says why", (reason, message) => {
  expect(stopMessage(reason)).toBe(message);
});
