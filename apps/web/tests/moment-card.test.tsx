import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { MomentCard } from "../components/moment-card";
import { moment } from "./moments";

const motion = vi.hoisted(() => ({ animate: vi.fn() }));

vi.mock("motion/react", async (original) => ({
  ...(await original<typeof import("motion/react")>()),
  useAnimate: () => [{ current: null }, motion.animate],
}));

afterEach(() => {
  motion.animate.mockClear();
  cleanup();
  vi.useRealTimers();
});

const card = (fields = {}, startedAt: string | null = null) =>
  render(
    <MomentCard
      moment={moment("a", 3733, fields)}
      broadcastStartedAt={startedAt}
      onRate={vi.fn()}
    />,
  );

test("shows the stream time, kind, title, detail, first quote and hype", () => {
  const quote = (text: string) => ({
    type: "transcript",
    capture_id: "c",
    seq: 1,
    stream_time: 3733,
    quote: text,
  });

  card({
    kind: "goal",
    title: "Late winner",
    detail: "A header from a corner.",
    evidence: [quote("what a goal"), quote("second quote")],
    hype: 82,
  });

  const text = screen.getByRole("article").textContent;
  for (const part of ["1:02:13", "goal", "Late winner", "A header from a corner.", "Hype 82"]) {
    expect(text).toContain(part);
  }
  expect(text).toContain("what a goal");
  expect(text).not.toContain("second quote");
});

test("a YouTube card links to the video at the time in the link", () => {
  card({ deep_link: "https://www.youtube.com/watch?v=4t4AQ15yj1M&t=3703s" });

  const link = screen.getByRole("link", { name: "Watch at 1:01:43" });
  expect(link.getAttribute("href")).toBe("https://www.youtube.com/watch?v=4t4AQ15yj1M&t=3703s");
  expect(link.getAttribute("target")).toBe("_blank");
});

test("a YouTube link without a time doesn't claim one", () => {
  card({ deep_link: "https://www.youtube.com/watch?v=4t4AQ15yj1M" });

  expect(screen.getByRole("link", { name: "Watch on YouTube" })).toBeTruthy();
});

test("a Twitch card opens the channel and says how long ago it happened", () => {
  vi.useFakeTimers({ now: new Date("2026-12-16T13:14:13Z") });

  card({ deep_link: "https://www.twitch.tv/somebody" }, "2026-12-16T12:00:00Z");

  const link = screen.getByRole("link", { name: "Open channel · 12 min ago" });
  expect(link.getAttribute("href")).toBe("https://www.twitch.tv/somebody");
});

test("a Twitch card of a broadcast with no known start just opens the channel", () => {
  card({ deep_link: "https://www.twitch.tv/somebody" });

  expect(screen.getByRole("link", { name: "Open channel" })).toBeTruthy();
});

test("an HLS card has no link", () => {
  card({ deep_link: null });

  expect(screen.queryByRole("link")).toBeNull();
});

test("an extension highlights the card for a moment", () => {
  vi.useFakeTimers();
  const { rerender } = render(
    <MomentCard moment={moment("a", 10)} broadcastStartedAt={null} onRate={vi.fn()} />,
  );
  const highlighted = () => screen.getByRole("article").hasAttribute("data-updated");
  expect(highlighted()).toBe(false);

  rerender(
    <MomentCard
      moment={moment("a", 10, { stream_time_end: 40, title: "Longer" })}
      broadcastStartedAt={null}
      onRate={vi.fn()}
    />,
  );

  expect(highlighted()).toBe(true);
  act(() => vi.advanceTimersByTime(3000));
  expect(highlighted()).toBe(false);
});

const up = () => screen.getByRole("button", { name: "Good moment" });
const down = () => screen.getByRole("button", { name: "Bad moment" });
const pressed = () => [up(), down()].map((button) => button.getAttribute("aria-pressed"));

function votable(my_rating: number | null, onRate = vi.fn(() => Promise.resolve())) {
  render(
    <MomentCard
      moment={moment("a", 10, { my_rating })}
      broadcastStartedAt={null}
      onRate={onRate}
    />,
  );
  return onRate;
}

test.each([
  [null, ["false", "false"]],
  [1, ["true", "false"]],
  [-1, ["false", "true"]],
])("a rating of %s shows as pressed buttons %s", (rating, expected) => {
  votable(rating);

  expect(pressed()).toEqual(expected);
});

test.each([
  [null, up, 1],
  [null, down, -1],
  [1, down, -1],
  [1, up, 0],
  [-1, down, 0],
])("from %s, a tap sends the new rating", async (rating, button, sent) => {
  const onRate = votable(rating);

  await act(async () => button().click());

  expect(onRate).toHaveBeenCalledWith(sent);
});

test("a second tap waits for the first to be saved", async () => {
  let saved = () => {};
  const onRate = votable(
    null,
    vi.fn(() => new Promise<void>((resolve) => (saved = resolve))),
  );

  await act(async () => up().click());
  await act(async () => down().click());
  expect(onRate).toHaveBeenCalledTimes(1);

  await act(async () => saved());
  await act(async () => down().click());
  expect(onRate).toHaveBeenCalledTimes(2);
});

test("says when a vote couldn't be saved", async () => {
  votable(
    null,
    vi.fn(() => Promise.reject(new Error("offline"))),
  );

  await act(async () => up().click());

  expect(screen.getByRole("alert").textContent).toBe("Couldn't save your vote.");
});

test("an updated card is animated, and a new one is not", () => {
  const show = (title: string) => (
    <MomentCard moment={moment("a", 10, { title })} broadcastStartedAt={null} onRate={vi.fn()} />
  );
  const { rerender } = render(show("First"));
  expect(motion.animate).not.toHaveBeenCalled();

  rerender(show("Second"));

  expect(motion.animate).toHaveBeenCalledTimes(1);
});
