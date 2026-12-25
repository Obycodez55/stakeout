import { expect, test, vi } from "vitest";

import { applyMoment, catchUp, mergeItems, type MomentEvent, type Timeline } from "../lib/timeline";
import { moment } from "./moments";

const timeline = (items: Timeline["items"], next_cursor: string | null = null): Timeline => ({
  items,
  next_cursor,
});
const ids = (t: Timeline) => t.items.map((item) => item.id);

test("a new moment goes on top", () => {
  const after = applyMoment(timeline([moment("a", 10)]), moment("b", 20));

  expect(ids(after)).toEqual(["b", "a"]);
});

test("a late moment lands in stream time order, ties by id", () => {
  const before = timeline([moment("d", 30), moment("b", 10)]);

  const after = applyMoment(applyMoment(before, moment("c", 20)), moment("a", 10));

  expect(ids(after)).toEqual(["d", "c", "b", "a"]);
});

test("an extended moment changes in place and keeps the viewer's vote", () => {
  const before = timeline([moment("b", 20, { my_rating: 1 }), moment("a", 10)]);
  const event: MomentEvent & { my_rating?: unknown } = moment("b", 20, {
    stream_time_end: 40,
    title: "Longer",
  });
  delete event.my_rating;

  const after = applyMoment(before, event);

  expect(ids(after)).toEqual(["b", "a"]);
  expect(after.items[0]).toMatchObject({ title: "Longer", stream_time_end: 40, my_rating: 1 });
});

test("the same moment twice is one moment, and an older copy doesn't undo an extension", () => {
  const extended = moment("a", 10, { stream_time_end: 40, title: "Longer" });

  const after = mergeItems(timeline([extended]), [moment("a", 10)]);

  expect(after.items).toEqual([extended]);
});

test("a moment older than the loaded pages is left for scrolling to reach", () => {
  const before = timeline([moment("c", 30), moment("b", 20)], "older");

  expect(ids(applyMoment(before, moment("a", 10)))).toEqual(["c", "b"]);
  expect(ids(applyMoment(timeline(before.items), moment("a", 10)))).toEqual(["c", "b", "a"]);
});

test("catching up reads newest pages until it meets what's already there", async () => {
  const current = timeline([moment("b", 20), moment("a", 10)], "older");
  const fetchPage = vi
    .fn()
    .mockResolvedValueOnce(timeline([moment("e", 50), moment("d", 40)], "p2"))
    .mockResolvedValueOnce(timeline([moment("c", 30), moment("b", 20)], "p3"));

  const after = await catchUp(() => current, fetchPage);

  expect(fetchPage.mock.calls).toEqual([[undefined], ["p2"]]);
  expect(ids(after)).toEqual(["e", "d", "c", "b", "a"]);
  expect(after.next_cursor).toBe("older");
});

test("catching up with nothing loaded takes one page", async () => {
  const page = timeline([moment("a", 10)], "older");
  const fetchPage = vi.fn().mockResolvedValue(page);

  expect(await catchUp(() => undefined, fetchPage)).toEqual(page);
  expect(fetchPage).toHaveBeenCalledTimes(1);
});

test("catching up past too large a gap starts over from the newest", async () => {
  const current = timeline([moment("a", 1)]);
  let next = 1000;
  const fetchPage = vi.fn(async () => {
    next -= 1;
    return timeline([moment(`m${next}`, next)], `after-${next}`);
  });

  const after = await catchUp(() => current, fetchPage);

  expect(fetchPage.mock.calls.length).toBeLessThanOrEqual(10);
  expect(ids(after)).not.toContain("a");
  expect(after.next_cursor).toBe(`after-${next}`);
});
