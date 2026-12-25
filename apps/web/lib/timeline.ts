import type { components } from "@stakeout/api-client";

export type TimelineMoment = components["schemas"]["TimelineItem"];
export type MomentEvent = components["schemas"]["MomentOut"];
export type Timeline = components["schemas"]["Timeline"];

const MAX_CATCH_UP_PAGES = 10;

// Newest first, the order `/timeline?order=desc` pages in.
export function compareMoments(a: MomentEvent, b: MomentEvent): number {
  return b.stream_time_start - a.stream_time_start || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0);
}

export function mergeItems(timeline: Timeline, incoming: (MomentEvent | TimelineMoment)[]) {
  const byId = new Map(timeline.items.map((item) => [item.id, item]));
  for (const moment of incoming) {
    const known = byId.get(moment.id);
    // A moment only ever grows, so a shorter copy was read before the one already here.
    if (known && moment.stream_time_end < known.stream_time_end) continue;
    byId.set(moment.id, { my_rating: null, ...known, ...moment });
  }
  return { ...timeline, items: [...byId.values()].sort(compareMoments) };
}

export const timelineKey = (streamId: string) => ["timeline", streamId];

/** Adds the page that `cursor` asked for to the older end. */
export function appendPage(timeline: Timeline, cursor: string, page: Timeline): Timeline {
  // A reload may have started the list over, and this page no longer follows it.
  if (timeline.next_cursor !== cursor) return timeline;
  return { ...mergeItems(timeline, page.items), next_cursor: page.next_cursor };
}

export function applyMoment(timeline: Timeline, moment: MomentEvent): Timeline {
  const oldest = timeline.items.at(-1);
  // Showing it now would put it ahead of newer moments that haven't been loaded.
  const unloaded =
    timeline.next_cursor !== null &&
    oldest !== undefined &&
    compareMoments(moment, oldest) > 0 &&
    !timeline.items.some((item) => item.id === moment.id);
  return unloaded ? timeline : mergeItems(timeline, [moment]);
}

export function setRating(timeline: Timeline, id: string, rating: number | null): Timeline {
  const items = timeline.items.map((i) => (i.id === id ? { ...i, my_rating: rating } : i));
  return { ...timeline, items };
}

/** Reads newest pages until they meet what's already loaded, so nothing is skipped over. */
export async function catchUp(
  read: () => Timeline | undefined,
  fetchPage: (cursor?: string) => Promise<Timeline>,
): Promise<Timeline> {
  const known = new Set(read()?.items.map((item) => item.id));
  const fresh: TimelineMoment[] = [];
  let cursor: string | undefined;
  for (let pages = 1; ; pages++) {
    const page = await fetchPage(cursor);
    fresh.push(...page.items);
    const current = read();
    if (current && page.items.some((item) => known.has(item.id))) return mergeItems(current, fresh);
    if (!known.size || !page.next_cursor || pages === MAX_CATCH_UP_PAGES) {
      const arrivedMeanwhile = current?.items.filter((item) => !known.has(item.id)) ?? [];
      return mergeItems({ items: fresh, next_cursor: page.next_cursor }, arrivedMeanwhile);
    }
    cursor = page.next_cursor;
  }
}

export function formatStreamTime(seconds: number): string {
  const whole = Math.floor(seconds);
  const [hours, minutes] = [Math.floor(whole / 3600), Math.floor(whole / 60) % 60];
  const two = (value: number) => String(value).padStart(2, "0");
  const rest = two(whole % 60);
  return hours ? `${hours}:${two(minutes)}:${rest}` : `${minutes}:${rest}`;
}
