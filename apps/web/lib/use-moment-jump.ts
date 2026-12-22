"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { api } from "./browser-api";
import { loadThrough, momentsAt, type Found, type TimelineSource } from "./moment-jump";
import { timelineKey, type Timeline, type TimelineMoment } from "./timeline";

export async function fetchTimeline(
  streamId: string,
  query: Parameters<TimelineSource["fetchPage"]>[0],
): Promise<Timeline> {
  const { data, response } = await api.GET("/v1/streams/{id}/timeline", {
    params: { path: { id: streamId }, query },
  });
  if (!data) throw new Error(`Couldn't load the timeline (${response.status})`);
  return data;
}

interface Selection extends Found {
  time: number;
  status: "loading" | "ready" | "failed";
}

/** Selects the moments around a time on the hype graph and brings them into view. */
export function useMomentJump(streamId: string, items: TimelineMoment[] | undefined) {
  const client = useQueryClient();
  const [selection, setSelection] = useState<Selection | null>(null);
  const latest = useRef(0);
  const scrollTo = useRef<string | null>(null);

  const source: TimelineSource = {
    read: () => client.getQueryData<Timeline>(timelineKey(streamId))!,
    write: (update) =>
      client.setQueryData<Timeline>(timelineKey(streamId), (old) => old && update(old)),
    fetchPage: (query) => fetchTimeline(streamId, query),
  };

  async function select(time: number, find: () => Promise<Found>) {
    const turn = ++latest.current;
    setSelection({ time, ids: [], status: "loading" });
    let next: Selection;
    try {
      next = { time, status: "ready", ...(await find()) };
    } catch {
      next = { time, ids: [], status: "failed" };
    }
    // A later tap has taken over.
    if (turn !== latest.current) return;
    scrollTo.current = next.ids[0] ?? null;
    setSelection(next);
  }

  useEffect(() => {
    if (!scrollTo.current) return;
    const card = document.querySelector(`[data-moment-id="${scrollTo.current}"]`);
    if (!card) return;
    scrollTo.current = null;
    card.closest("li")?.scrollIntoView({ block: "start" });
  }, [selection, items]);

  return {
    selection,
    jumpTo: (time: number) => void select(time, () => momentsAt(time, source)),
    showNearest: () => {
      const nearest = selection?.nearest;
      if (!nearest) return;
      void select(selection.time, async () => {
        await loadThrough(nearest.stream_time_start, source);
        return { ids: [nearest.id] };
      });
    },
  };
}
