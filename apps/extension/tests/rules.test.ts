import { beforeEach, expect, test } from "vitest";

import { Rules } from "../lib/rules";
import type { Problem, Stream, TabState } from "../lib/sites";

const stream: Stream = { platform: "twitch", url: "https://www.twitch.tv/lofigirl", title: "Lofi" };
const ready: TabState = { status: "ready", stream };
const unusable = (problem: Problem): TabState => ({ status: "unusable", problem, stream });

let now: number;
let rules: Rules;

beforeEach(() => {
  now = 0;
  rules = new Rules(stream.url, () => now);
});

/** Lets `seconds` pass, with the tab reporting `state` each second; null is silence. */
function pass(seconds: number, state: TabState | null = ready) {
  const notes: string[] = [];
  let ended: string | undefined;
  for (let i = 0; i < seconds; i++) {
    now += 1000;
    if (state) rules.report(state);
    const tick = rules.tick();
    if (tick.notify) notes.push(tick.notify);
    ended ??= tick.end;
  }
  return { notes, ended };
}

function live() {
  rules.connected(true);
  pass(5);
  rules.acked();
}

test("doesn't claim to be watching until a chunk is on the timeline", () => {
  expect(rules.status()).toEqual({ phase: "starting" });
  rules.connected(true);
  pass(5);
  expect(rules.status()).toEqual({ phase: "starting" });

  rules.acked();

  expect(rules.status()).toEqual({ phase: "watching" });
  expect(rules.usable).toBe(true);
});

test.each(["paused", "behind", "muted", "ad", "stalled", "unreadable"] as const)(
  "a %s player stops the sound counting and says why",
  (problem) => {
    live();

    rules.report(unusable(problem));

    expect(rules.usable).toBe(false);
    expect(rules.status()).toEqual({ phase: "unusable", problem });
  },
);

test("after a problem, it's watching again only once a chunk arrives", () => {
  live();
  pass(3, unusable("ad"));
  pass(2);

  expect(rules.status()).toEqual({ phase: "starting" });
  rules.acked();
  expect(rules.status()).toEqual({ phase: "watching" });
});

test.each<[string, TabState]>([
  ["another stream", { status: "ready", stream: { ...stream, url: "https://www.twitch.tv/x" } }],
  ["another page of the site", { status: "none" }],
  ["a recording", { status: "unusable", problem: "recording" }],
])("a tab that now shows %s sends nothing", (_, state) => {
  live();

  rules.report(state);

  expect(rules.usable).toBe(false);
  expect(rules.status()).toEqual({ phase: "unusable", problem: "moved" });
});

test("a tab that goes quiet counts as gone elsewhere", () => {
  live();

  pass(2, null);
  expect(rules.usable).toBe(true);
  pass(2, null);

  expect(rules.status()).toEqual({ phase: "unusable", problem: "moved" });
});

test.each(["paused", "not_live"] as const)("%s for more than 60 s ends capture", (problem) => {
  live();

  expect(pass(60, unusable(problem)).ended).toBeUndefined();
  expect(pass(1, unusable(problem)).ended).toBe(problem);
});

test("a pause that is broken off starts counting again", () => {
  live();
  pass(50, unusable("paused"));
  pass(1);

  expect(pass(50, unusable("paused")).ended).toBeUndefined();
});

test("a muted player doesn't end capture, however long it stays muted", () => {
  live();

  expect(pass(600, unusable("muted")).ended).toBeUndefined();
});

test("says once that the browser has been offline for a minute", () => {
  live();
  rules.connected(false);
  expect(rules.status()).toEqual({ phase: "reconnecting" });

  expect(pass(60).notes).toEqual([]);
  expect(pass(120).notes).toEqual(["offline"]);

  rules.connected(true);
  expect(rules.status()).toEqual({ phase: "starting" });
  rules.connected(false);
  expect(pass(70).notes).toEqual(["offline"]);
});
