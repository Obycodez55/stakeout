import { describe, expect, test } from "vitest";

import { popupView } from "../lib/popup";
import type { Problem, Stream, TabState } from "../lib/sites";

const stream: Stream = {
  platform: "twitch",
  url: "https://www.twitch.tv/lofigirl",
  title: "LofiGirl: beats",
};
const ready: TabState = { status: "ready", stream };
const unusable = (problem: Problem): TabState => ({ status: "unusable", problem, stream });

test("a usable live tab shows the stream and offers to follow it", () => {
  expect(popupView(ready)).toEqual({
    stream: "LofiGirl: beats · Twitch",
    message: "",
    watch: true,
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
  expect(popupView(unusable(problem))).toEqual({
    stream: "LofiGirl: beats · Twitch",
    message,
    watch: false,
  });
});

test.each([
  ["a recording", { status: "unusable", problem: "recording" }, /^This is a recording\./],
  ["another page of the site", { status: "none" }, /^Open a live stream on YouTube or Twitch\.$/],
  ["a tab with no reader", null, /If this tab is one, reload it\.$/],
] as const)("%s names no stream", (_, tab, message) => {
  const view = popupView(tab);

  expect(view).toMatchObject({ stream: "", watch: false });
  expect(view.message).toMatch(message);
});

test("while the player is being checked there's nothing to press", () => {
  expect(popupView({ status: "checking", stream })).toMatchObject({
    message: "Checking the player…",
    watch: false,
  });
});

describe("after pressing Watch this for me", () => {
  const followed = { url: stream.url };

  test("it says the stream is followed, and never that the browser is watching", () => {
    const view = popupView(ready, followed);

    expect(view).toMatchObject({ message: "You're following this stream.", watch: false });
    expect(popupView(unusable("muted"), followed).message).toBe(
      "You're following this stream. The player is muted. Unmute it.",
    );
  });

  test("a refusal shows its reason and can be tried again", () => {
    const view = popupView(ready, { url: stream.url, refused: "Capture is turned off." });

    expect(view).toMatchObject({ message: "Capture is turned off.", watch: true });
  });

  test("another stream in the tab starts over", () => {
    const view = popupView(ready, { url: "https://www.twitch.tv/monstercat" });

    expect(view).toMatchObject({ message: "", watch: true });
  });
});
