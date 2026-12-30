"use client";

import { ThumbsDown, ThumbsUp } from "lucide-react";
import { useAnimate, useReducedMotion } from "motion/react";
import { useEffect, useState } from "react";

import { formatStreamTime, type TimelineMoment } from "@/lib/timeline";
import { cn } from "@/lib/utils";

const HIGHLIGHT_MS = 2000;

export type Rating = 1 | -1 | 0;

interface Props {
  moment: TimelineMoment;
  broadcastStartedAt: string | null;
  /** Rejects when the vote wasn't saved. */
  onRate: (rating: Rating) => Promise<void>;
  /** One of the moments picked on the hype graph. */
  selected?: boolean;
}

export function MomentCard({ moment, broadcastStartedAt, onRate, selected }: Props) {
  const version = `${moment.stream_time_end} ${moment.title}`;
  const [shown, setShown] = useState(version);
  const [updated, setUpdated] = useState(false);
  if (shown !== version) {
    setShown(version);
    setUpdated(true);
  }
  const [article, animate] = useAnimate<HTMLElement>();
  const reducedMotion = useReducedMotion();
  useEffect(() => {
    if (!updated) return;
    if (!reducedMotion) animate(article.current, { opacity: [0.4, 1] }, { duration: 0.6 });
    const timer = setTimeout(() => setUpdated(false), HIGHLIGHT_MS);
    return () => clearTimeout(timer);
  }, [updated, version, reducedMotion, animate, article]);

  const quote = moment.evidence[0]?.quote;
  return (
    <article
      ref={article}
      data-moment-id={moment.id}
      data-updated={updated || undefined}
      data-selected={selected || undefined}
      className={cn(
        "space-y-2 rounded-lg border bg-card p-4 transition-colors duration-700 motion-reduce:transition-none",
        updated && "border-foreground/50",
        selected && "border-signal ring-1 ring-signal",
      )}
    >
      <p className="flex items-center gap-2 text-sm text-muted-foreground">
        <span className="font-mono tabular-nums">{formatStreamTime(moment.stream_time_start)}</span>
        <span className="capitalize">{moment.kind}</span>
        {moment.hype !== null && (
          <span className="ml-auto rounded-full border border-signal px-2 text-xs font-medium text-signal">
            Hype {moment.hype}
          </span>
        )}
      </p>
      <h3 className="font-medium break-words">{moment.title}</h3>
      {moment.detail && <p className="text-sm break-words">{moment.detail}</p>}
      {quote && (
        <blockquote className="border-l-2 pl-3 text-sm break-words text-muted-foreground">
          {quote}
        </blockquote>
      )}
      <div className="flex flex-wrap items-center gap-2">
        {moment.deep_link && (
          <WatchLink
            link={moment.deep_link}
            streamTime={moment.stream_time_start}
            broadcastStartedAt={broadcastStartedAt}
          />
        )}
        <Votes rating={moment.my_rating} onRate={onRate} />
      </div>
    </article>
  );
}

const VOTES = [
  { value: 1, label: "Good moment", Icon: ThumbsUp },
  { value: -1, label: "Bad moment", Icon: ThumbsDown },
] as const;

function Votes({ rating, onRate }: { rating: number | null; onRate: Props["onRate"] }) {
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);

  async function vote(value: 1 | -1) {
    // Two requests in flight could be stored in either order.
    if (saving) return;
    setSaving(true);
    setFailed(false);
    try {
      await onRate(rating === value ? 0 : value);
    } catch {
      setFailed(true);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="ml-auto flex items-center gap-1">
      {failed && (
        <p role="alert" className="text-sm text-destructive">
          Couldn&apos;t save your vote.
        </p>
      )}
      {VOTES.map(({ value, label, Icon }) => (
        <button
          key={value}
          type="button"
          aria-label={label}
          aria-pressed={rating === value}
          onClick={() => void vote(value)}
          className={cn(
            "flex size-10 items-center justify-center rounded-md text-muted-foreground hover:bg-muted",
            rating === value && "bg-muted text-foreground",
          )}
        >
          <Icon aria-hidden className={cn("size-4", rating === value && "fill-current")} />
        </button>
      ))}
    </div>
  );
}

export function WatchLink({
  link,
  streamTime,
  broadcastStartedAt,
}: {
  link: string;
  streamTime: number;
  broadcastStartedAt: string | null;
}) {
  return (
    <a
      href={link}
      target="_blank"
      rel="noreferrer"
      className="inline-block text-sm font-medium underline underline-offset-4"
      // "12 min ago" is older by the time the browser renders it than when the server did.
      suppressHydrationWarning
    >
      {linkLabel(link, streamTime, broadcastStartedAt)}
    </a>
  );
}

function linkLabel(link: string, streamTime: number, broadcastStartedAt: string | null) {
  const url = new URL(link);
  if (url.hostname.endsWith("twitch.tv")) {
    if (!broadcastStartedAt) return "Open channel";
    const age = (Date.now() - Date.parse(broadcastStartedAt)) / 1000 - streamTime;
    return `Open channel · ${ago(Math.max(0, Math.floor(age)))}`;
  }
  const at = url.searchParams.get("t");
  return at ? `Watch at ${formatStreamTime(parseInt(at, 10))}` : "Watch on YouTube";
}

function ago(seconds: number) {
  if (seconds < 60) return `${seconds} s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  return `${Math.floor(seconds / 3600)} h ago`;
}
