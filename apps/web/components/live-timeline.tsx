"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useEffect, useEffectEvent, useRef, useState } from "react";

import { MomentCard, type Rating } from "@/components/moment-card";
import { scrolledPast, ScrollAnchor } from "@/components/scroll-anchor";
import { api } from "@/lib/browser-api";
import {
  applyMoment,
  catchUp,
  compareMoments,
  mergeItems,
  setRating,
  type Timeline,
  type TimelineMoment,
} from "@/lib/timeline";
import { useStreamEvents } from "@/lib/use-stream-events";

const PAGE_SIZE = 20;

interface Props {
  streamId: string;
  broadcastStartedAt: string | null;
  /** The server's first page, newest first. */
  initial?: Timeline;
}

export function LiveTimeline({ streamId, broadcastStartedAt, initial }: Props) {
  const client = useQueryClient();
  const router = useRouter();
  const queryKey = ["timeline", streamId];
  const read = () => client.getQueryData<Timeline>(queryKey);

  async function fetchPage(cursor?: string) {
    const { data, response } = await api.GET("/v1/streams/{id}/timeline", {
      params: { path: { id: streamId }, query: { order: "desc", limit: PAGE_SIZE, cursor } },
    });
    if (!data) throw new Error(`Couldn't load the timeline (${response.status})`);
    return data;
  }

  const { data, isError, refetch } = useQuery({
    queryKey,
    queryFn: () => catchUp(read, fetchPage),
    initialData: initial,
    // Live events keep it current, and reconnecting reloads it.
    staleTime: Infinity,
  });
  useStreamEvents(streamId, {
    onMoment: (moment) =>
      client.setQueryData<Timeline>(queryKey, (old) => old && applyMoment(old, moment)),
    onReload: () => void refetch(),
    // The header is rendered on the server.
    onStatus: () => router.refresh(),
  });

  async function rate(momentId: string, rating: Rating) {
    const before = read()?.items.find((item) => item.id === momentId)?.my_rating ?? null;
    const show = (value: number | null) =>
      client.setQueryData<Timeline>(queryKey, (old) => old && setRating(old, momentId, value));
    show(rating || null);
    const { data } = await api
      .POST("/v1/moments/{moment_id}/feedback", {
        params: { path: { moment_id: momentId } },
        body: { rating },
      })
      .catch(() => ({ data: undefined }));
    if (!data) {
      show(before);
      throw new Error("Couldn't save the vote");
    }
    // A reload still under way may have been read before the vote was stored, so start it over.
    if (client.isFetching({ queryKey })) void refetch();
    show(data.rating);
  }

  const older = useMutation({
    mutationFn: async (cursor: string) => {
      const page = await fetchPage(cursor);
      client.setQueryData<Timeline>(queryKey, (old) =>
        // A reload may have started the list over, and this page no longer follows it.
        old?.next_cursor === cursor
          ? { ...mergeItems(old, page.items), next_cursor: page.next_cursor }
          : old,
      );
    },
  });
  const cursor = data?.next_cursor ?? null;
  const end = useRef<HTMLDivElement>(null);
  const { mutate, isPending, isError: olderFailed } = older;
  useEffect(() => {
    if (!cursor || isPending || olderFailed) return;
    const observer = new IntersectionObserver(([entry]) => entry.isIntersecting && mutate(cursor), {
      rootMargin: "400px",
    });
    observer.observe(end.current!);
    return () => observer.disconnect();
  }, [cursor, isPending, olderFailed, mutate]);

  const list = useRef<HTMLDivElement>(null);
  const unseen = useUnseen(list, data?.items ?? []);

  if (!data) {
    return isError ? (
      <p className="text-muted-foreground">Can&apos;t load the timeline.</p>
    ) : (
      <p className="text-muted-foreground">Loading moments…</p>
    );
  }

  return (
    <section aria-label="Timeline">
      {unseen > 0 && (
        <button
          type="button"
          onClick={() => list.current?.scrollIntoView()}
          className="fixed top-[calc(env(safe-area-inset-top)+0.75rem)] left-1/2 z-10 -translate-x-1/2 rounded-full bg-primary px-4 py-2 text-sm font-medium text-primary-foreground shadow-lg"
        >
          {unseen} new {unseen === 1 ? "moment" : "moments"}
        </button>
      )}
      <ScrollAnchor listRef={list}>
        {data.items.length ? (
          <ol className="space-y-3">
            {data.items.map((moment) => (
              <li key={moment.id}>
                <MomentCard
                  moment={moment}
                  broadcastStartedAt={broadcastStartedAt}
                  onRate={(rating) => rate(moment.id, rating)}
                />
              </li>
            ))}
          </ol>
        ) : (
          <p className="text-muted-foreground">No moments yet.</p>
        )}
      </ScrollAnchor>
      <div ref={end} />
      {olderFailed && cursor && (
        <button
          type="button"
          onClick={() => mutate(cursor)}
          className="mt-3 w-full rounded-md border p-2 text-sm font-medium"
        >
          Load older
        </button>
      )}
    </section>
  );
}

/** How many moments have arrived above the newest one seen before scrolling away. */
function useUnseen(list: React.RefObject<HTMLDivElement | null>, items: TimelineMoment[]) {
  const [newestSeen, setNewestSeen] = useState<TimelineMoment | null>(null);

  const onScroll = useEffectEvent(() => {
    const away = list.current !== null && scrolledPast(list.current);
    setNewestSeen((seen) => (away ? (seen ?? items[0] ?? null) : null));
  });
  useEffect(() => {
    const listener = () => onScroll();
    window.addEventListener("scroll", listener, { passive: true });
    // ScrollAnchor keeps the place itself; the browser doing it too would move it twice.
    const root = document.documentElement;
    root.style.overflowAnchor = "none";
    return () => {
      window.removeEventListener("scroll", listener);
      root.style.overflowAnchor = "";
    };
  }, []);

  return newestSeen ? items.filter((item) => compareMoments(item, newestSeen) < 0).length : 0;
}
