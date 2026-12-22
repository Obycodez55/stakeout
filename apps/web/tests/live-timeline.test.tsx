import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { LiveTimeline } from "../components/live-timeline";
import { moment, type Item } from "./moments";

const live = vi.hoisted(() => ({
  onMoment: (() => {}) as (moment: unknown) => void,
  onReload: () => {},
  get: vi.fn(),
  post: vi.fn(),
  reducedMotion: false,
}));

vi.mock("motion/react", async (original) => ({
  ...(await original<typeof import("motion/react")>()),
  useReducedMotion: () => live.reducedMotion,
}));

vi.mock("@/components/hype-graph", () => ({ HypeGraph: () => null }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: () => {} }) }));
vi.mock("@/lib/use-stream-events", () => ({
  useStreamEvents: (_: string, handlers: typeof live) => Object.assign(live, handlers),
}));
vi.mock("@/lib/browser-api", () => ({ api: { GET: live.get, POST: live.post } }));

const CARD = 100;
let scrolled = 0;
let reachEnd: () => void;

const cards = () => [...document.querySelectorAll<HTMLElement>("[data-moment-id]")];
const titles = () => cards().map((card) => card.querySelector("h3")?.textContent);
// jsdom has no layout: cards stack 100px apart from the top of the page.
const top = (element: Element) => {
  const index = cards().indexOf(element as HTMLElement);
  return (index < 0 ? 0 : index * CARD) - scrolled;
};

beforeEach(() => {
  scrolled = 0;
  live.reducedMotion = false;
  live.get.mockReset();
  live.post.mockReset();
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
    const y = top(this);
    return { top: y, bottom: y + CARD } as DOMRect;
  });
  window.scrollBy = vi.fn((_: unknown, y?: number) => {
    scrolled += y ?? 0;
  }) as typeof window.scrollBy;
  Element.prototype.scrollIntoView = vi.fn(() => {
    scrolled = 0;
    fireEvent.scroll(window);
  });
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      constructor(callback: IntersectionObserverCallback) {
        reachEnd = () =>
          callback([{ isIntersecting: true } as IntersectionObserverEntry], this as never);
      }
      observe() {}
      disconnect() {}
    },
  );
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function show(items: Item[], next_cursor: string | null = null) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <LiveTimeline
        streamId="stream-1"
        broadcastStartedAt={null}
        initial={{ items, next_cursor }}
      />
    </QueryClientProvider>,
  );
}

// TanStack Query tells its subscribers on the next timer tick.
const settle = (action: () => void) =>
  act(async () => {
    action();
    await new Promise((resolve) => setTimeout(resolve, 5));
  });
const arrive = (item: Item) => settle(() => live.onMoment(item));
const scrollTo = (y: number) => {
  scrolled = y;
  act(() => void fireEvent.scroll(window));
};

test("at the top, new moments just appear", async () => {
  show([moment("a", 10)]);

  await arrive(moment("b", 20));

  expect(titles()).toEqual(["Moment b", "Moment a"]);
  expect(screen.queryByRole("button", { name: /new moment/ })).toBeNull();
  expect(window.scrollBy).not.toHaveBeenCalled();
});

test("scrolled down, the list stays put and a pill counts what's new", async () => {
  show([moment("c", 30), moment("b", 20), moment("a", 10)]);
  scrollTo(150);
  const reading = cards()[1];
  const before = top(reading);

  await arrive(moment("d", 40));
  await arrive(moment("e", 50));

  expect(top(reading)).toBe(before);
  fireEvent.click(screen.getByRole("button", { name: "2 new moments" }));
  expect(scrolled).toBe(0);
  // The newest card's scroll margin is what keeps it clear of the hype strip.
  expect(vi.mocked(Element.prototype.scrollIntoView).mock.contexts).toEqual([
    cards()[0].closest("li"),
  ]);
  expect(screen.queryByRole("button", { name: /new moment/ })).toBeNull();
});

test("scrolled down, a late moment slots in without moving the scroll or raising the pill", async () => {
  show([moment("d", 40), moment("c", 30), moment("a", 10)]);
  scrollTo(250);
  const reading = cards()[2];
  const before = top(reading);

  await arrive(moment("b", 20));

  expect(titles()).toEqual(["Moment d", "Moment c", "Moment b", "Moment a"]);
  expect(top(reading)).toBe(before);
  expect(screen.queryByRole("button", { name: /new moment/ })).toBeNull();
});

test("an extended moment updates its card in place", async () => {
  show([moment("b", 20), moment("a", 10)]);
  const card = cards()[1];

  await arrive(moment("a", 10, { stream_time_end: 60, title: "Still going" }));

  expect(titles()).toEqual(["Moment b", "Still going"]);
  expect(cards()[1]).toBe(card);
});

test("scrolling to the end loads older moments", async () => {
  live.get.mockResolvedValue({
    data: { items: [moment("a", 10)], next_cursor: null },
    response: { status: 200 },
  });
  show([moment("b", 20)], "older");

  await settle(() => reachEnd());

  expect(live.get).toHaveBeenCalledWith("/v1/streams/{id}/timeline", {
    params: {
      path: { id: "stream-1" },
      query: { order: "desc", limit: 20, cursor: "older" },
    },
  });
  expect(titles()).toEqual(["Moment b", "Moment a"]);
});

test("offers to try again when older moments can't be loaded", async () => {
  live.get.mockResolvedValue({ response: { status: 500 } });
  show([moment("b", 20)], "older");

  await settle(() => reachEnd());
  live.get.mockResolvedValue({
    data: { items: [moment("a", 10)], next_cursor: null },
    response: { status: 200 },
  });
  await settle(() => fireEvent.click(screen.getByRole("button", { name: "Load older" })));

  expect(titles()).toEqual(["Moment b", "Moment a"]);
});

test("reloading brings in what was missed", async () => {
  live.get.mockResolvedValue({
    data: { items: [moment("b", 20), moment("a", 10)], next_cursor: null },
    response: { status: 200 },
  });
  show([moment("a", 10)]);

  await settle(() => live.onReload());

  expect(titles()).toEqual(["Moment b", "Moment a"]);
});

test("says so when there are no moments yet", () => {
  show([]);

  expect(screen.getByText("No moments yet.")).toBeTruthy();
});

const up = () => screen.getByRole("button", { name: "Good moment" });
const voted = () => up().getAttribute("aria-pressed");
const saved = (rating: number | null) => ({ data: { moment_id: "a", rating } });

test("a vote shows at once, is sent, and survives an update to the moment", async () => {
  live.post.mockResolvedValue(saved(1));
  show([moment("a", 10)]);

  await settle(() => up().click());
  const update: Partial<Item> = moment("a", 10, { stream_time_end: 40, title: "Longer" });
  delete update.my_rating;
  await arrive(update as Item);

  expect(live.post).toHaveBeenCalledWith("/v1/moments/{moment_id}/feedback", {
    params: { path: { moment_id: "a" } },
    body: { rating: 1 },
  });
  expect(titles()).toEqual(["Longer"]);
  expect(voted()).toBe("true");
});

test("a vote that can't be saved is taken back", async () => {
  live.post.mockResolvedValue({ error: {} });
  show([moment("a", 10)]);

  await settle(() => up().click());

  expect(voted()).toBe("false");
  expect(screen.getByRole("alert").textContent).toBe("Couldn't save your vote.");
});

test("a reload that was read before the vote doesn't undo it", async () => {
  const page = (my_rating: number | null) => ({
    data: { items: [moment("a", 10, { my_rating })], next_cursor: null },
    response: { status: 200 },
  });
  let arriveLate = () => {};
  live.get
    .mockImplementationOnce(
      () => new Promise((resolve) => (arriveLate = () => resolve(page(null)))),
    )
    .mockResolvedValue(page(1));
  live.post.mockResolvedValue(saved(1));
  show([moment("a", 10)]);

  await settle(() => live.onReload());
  await settle(() => up().click());
  await settle(() => arriveLate());

  expect(voted()).toBe("true");
});

test.each([
  [false, true],
  [true, false],
])("with reduced motion %s, a card that arrives fades in: %s", async (reduced, fades) => {
  live.reducedMotion = reduced;
  show([moment("a", 10)]);
  const opacity = () => Number(cards()[0].closest("li")?.style.opacity || 1);
  expect(opacity()).toBe(1);

  await arrive(moment("b", 20));

  expect(opacity() < 1).toBe(fades);
});
