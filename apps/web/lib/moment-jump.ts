import { mergeItems, type MomentEvent, type Timeline } from "./timeline";

export const SELECTION_REACH = 60;

export interface TimelineSource {
  read: () => Timeline;
  write: (update: (old: Timeline) => Timeline) => void;
  fetchPage: (query: {
    order: "asc" | "desc";
    start_at?: number;
    cursor?: string;
    limit: number;
  }) => Promise<Timeline>;
}

export interface Found {
  ids: string[];
  /** Set when nothing overlaps the selection. */
  nearest?: MomentEvent;
}

const covers = (timeline: Timeline, time: number) =>
  timeline.next_cursor === null || (timeline.items.at(-1)?.stream_time_start ?? Infinity) < time;

const overlapping = (items: MomentEvent[], time: number) =>
  items.filter(
    (m) =>
      m.stream_time_start <= time + SELECTION_REACH && m.stream_time_end >= time - SELECTION_REACH,
  );

function closest(items: (MomentEvent | undefined)[], time: number): MomentEvent | undefined {
  const distance = (m: MomentEvent) =>
    Math.max(0, m.stream_time_start - time, time - m.stream_time_end);
  return items
    .filter((m) => m !== undefined)
    .sort((a, b) => distance(a) - distance(b))
    .at(0);
}

function found(items: MomentEvent[], time: number, others: (MomentEvent | undefined)[]): Found {
  const ids = overlapping(items, time).map((m) => m.id);
  if (ids.length) return { ids };
  const nearest = closest(others, time);
  return nearest ? { ids, nearest } : { ids };
}

/** Loads older pages, leaving no hole in the list, until it reaches back past `time`. */
export async function loadThrough(time: number, { read, write, fetchPage }: TimelineSource) {
  while (!covers(read(), time)) {
    const cursor = read().next_cursor!;
    const page = await fetchPage({ order: "desc", cursor, limit: 100 });
    write((old) =>
      // A reload may have started the list over, and this page no longer follows it.
      old.next_cursor === cursor
        ? { ...mergeItems(old, page.items), next_cursor: page.next_cursor }
        : old,
    );
  }
}

export async function momentsAt(time: number, source: TimelineSource): Promise<Found> {
  const from = time - SELECTION_REACH;
  const { items } = source.read();
  if (covers(source.read(), from)) return found(items, time, items);

  // Ask what is there before loading everything back to it.
  const [older, newer] = await Promise.all([
    source.fetchPage({ order: "desc", start_at: time + SELECTION_REACH, limit: 20 }),
    source.fetchPage({ order: "asc", start_at: from, limit: 1 }),
  ]);
  const hits = overlapping(older.items, time);
  if (!hits.length) return found([], time, [older.items[0], newer.items[0]]);
  await loadThrough(Math.min(...hits.map((m) => m.stream_time_start)), source);
  const now = source.read().items;
  return found(now, time, now);
}
