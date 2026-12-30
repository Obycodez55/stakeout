"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { useRouter } from "next/navigation";
import { useEffect, useEffectEvent, useRef, useState, type ReactNode } from "react";

import { HypeGraph } from "@/components/hype-graph";
import { MomentCard, type Rating } from "@/components/moment-card";
import { scrolledPast, ScrollAnchor } from "@/components/scroll-anchor";
import { api } from "@/lib/browser-api";
import { foldPoint, hypeKey, type HypeSeries } from "@/lib/hype";
import {
  appendPage,
  applyMoment,
  catchUp,
  compareMoments,
  formatStreamTime,
  setRating,
  timelineKey,
  type Timeline,
  type TimelineMoment,
} from "@/lib/timeline";
import { fetchTimeline, useMomentJump } from "@/lib/use-moment-jump";
import { useStreamEvents } from "@/lib/use-stream-events";

const PAGE_SIZE = 20;

interface Props {
  streamId: string;
  broadcastStartedAt: string | null;
  /** The server's first page, newest first. */
  initial?: Timeline;
  initialHype?: HypeSeries;
  hypeEnd?: number | null;
  /** Sits between the hype graph and the moments. */
  children?: ReactNode;
}

export function LiveTimeline({
  streamId,
  broadcastStartedAt,
  initial,
  initialHype,
  hypeEnd = null,
  children,
}: Props) {
  const client = useQueryClient();
  const router = useRouter();
  const queryKey = timelineKey(streamId);
  const read = () => client.getQueryData<Timeline>(queryKey);

  const fetchPage = (cursor?: string) =>
    fetchTimeline(streamId, { order: "desc", limit: PAGE_SIZE, cursor });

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
    onHype: (point) =>
      client.setQueryData<HypeSeries>(hypeKey(streamId), (old) => old && foldPoint(old, point)),
    onReload: () => {
      void refetch();
      void client.refetchQueries({ queryKey: hypeKey(streamId) });
    },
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
      client.setQueryData<Timeline>(queryKey, (old) => old && appendPage(old, cursor, page));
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
  const { selection, jumpTo, showNearest } = useMomentJump(streamId, data?.items);
  const reducedMotion = useReducedMotion();
  const selected = new Set(selection?.ids);

  if (!data) {
    return (
      <>
        {children}
        <p className="text-muted-foreground">
          {isError ? "Can't load the timeline." : "Loading moments…"}
        </p>
      </>
    );
  }

  return (
    <section aria-label="Timeline">
      {unseen > 0 && (
        <button
          type="button"
          onClick={() => list.current?.querySelector("li")?.scrollIntoView()}
          // Below the hype strip that sticks to the top of a phone.
          className="fixed top-[calc(env(safe-area-inset-top)+0.75rem)] left-1/2 z-10 -translate-x-1/2 rounded-full bg-primary px-4 py-2 text-sm font-medium text-primary-foreground shadow-lg max-sm:top-[calc(env(safe-area-inset-top)+9.5rem)]"
        >
          {unseen} new {unseen === 1 ? "moment" : "moments"}
        </button>
      )}
      <HypeGraph
        streamId={streamId}
        streamEnd={hypeEnd}
        initial={initialHype}
        selected={selection?.time ?? null}
        onSelect={jumpTo}
      >
        <JumpNotice selection={selection} onNearest={showNearest} />
      </HypeGraph>
      {children && <div className="mb-6 space-y-6">{children}</div>}
      <ScrollAnchor listRef={list}>
        {data.items.length ? (
          <ol className="space-y-3">
            {/* Cards already there on the first render don't fade in. */}
            <AnimatePresence initial={false}>
              {data.items.map((moment) => (
                // Opacity only: a transform would move what ScrollAnchor measures.
                <motion.li
                  key={moment.id}
                  initial={reducedMotion ? false : { opacity: 0 }}
                  animate={{ opacity: 1 }}
                  className="scroll-mt-44 sm:scroll-mt-4"
                >
                  <MomentCard
                    moment={moment}
                    broadcastStartedAt={broadcastStartedAt}
                    onRate={(rating) => rate(moment.id, rating)}
                    selected={selected.has(moment.id)}
                  />
                </motion.li>
              ))}
            </AnimatePresence>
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

function JumpNotice({
  selection,
  onNearest,
}: {
  selection: ReturnType<typeof useMomentJump>["selection"];
  onNearest: () => void;
}) {
  if (!selection || selection.ids.length || selection.status === "loading") return null;
  if (selection.status === "failed") {
    return (
      <p role="alert" className="text-sm text-destructive">
        Couldn&apos;t load those moments. Tap again to retry.
      </p>
    );
  }
  return (
    <p role="status" className="text-sm text-muted-foreground">
      No moments here.{" "}
      {selection.nearest && (
        <button
          type="button"
          onClick={onNearest}
          className="cursor-pointer font-medium text-foreground underline underline-offset-4"
        >
          Show the nearest, at {formatStreamTime(selection.nearest.stream_time_start)}
        </button>
      )}
    </p>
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
