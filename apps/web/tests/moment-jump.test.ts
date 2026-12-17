import { expect, test, vi } from "vitest";

import { loadThrough, momentsAt, type TimelineSource } from "../lib/moment-jump";
import type { Timeline } from "../lib/timeline";
import { moment } from "./moments";

// Moments every 100 s from 0 to 900, each 5 s long, served like `/timeline`.
const all = Array.from({ length: 10 }, (_, i) => moment(`m${i}`, i * 100));

function source(loaded: number, stored = all) {
  const newestFirst = [...stored].reverse();
  let timeline: Timeline = {
    items: newestFirst.slice(0, loaded),
    next_cursor: loaded < stored.length ? String(loaded) : null,
  };
  const fetchPage = vi.fn(async (query: Parameters<TimelineSource["fetchPage"]>[0]) => {
    if (query.order === "asc") {
      const items = stored.filter((m) => m.stream_time_start >= query.start_at!);
      return { items: items.slice(0, query.limit), next_cursor: null };
    }
    const from = query.cursor
      ? Number(query.cursor)
      : newestFirst.findIndex((m) => m.stream_time_start <= query.start_at!);
    const end = from + 2;
    return {
      items: from < 0 ? [] : newestFirst.slice(from, end),
      next_cursor: end < stored.length ? String(end) : null,
    };
  });
  return {
    read: () => timeline,
    write: (update: (old: Timeline) => Timeline) => {
      timeline = update(timeline);
    },
    fetchPage,
  };
}

test("loaded moments overlapping a minute either side are found without asking", async () => {
  const timeline = source(4);

  expect(await momentsAt(750, timeline)).toEqual({ ids: ["m8", "m7"] });
  expect(timeline.fetchPage).not.toHaveBeenCalled();
});

test("a moment that is older than what's loaded is loaded, with nothing skipped", async () => {
  const timeline = source(2);

  expect(await momentsAt(300, timeline)).toEqual({ ids: ["m3"] });
  const loaded = timeline.read().items.map((m) => m.id);
  expect(loaded).toEqual(["m9", "m8", "m7", "m6", "m5", "m4", "m3", "m2"]);
});

test("a quiet stretch offers the nearest moment without loading everything", async () => {
  const gap = all.filter((m) => m.id !== "m2" && m.id !== "m3");
  const timeline = source(2, gap);

  const result = await momentsAt(220, timeline);

  expect(result).toEqual({ ids: [], nearest: expect.objectContaining({ id: "m1" }) });
  expect(timeline.read().items).toHaveLength(2);

  await loadThrough(100, timeline);
  expect(timeline.read().items.map((m) => m.id)).toContain("m1");
});

test("a stream without moments has no nearest one", async () => {
  expect(await momentsAt(10, source(0, []))).toEqual({ ids: [] });
});
