"use client";

import { useEffect, useState } from "react";

import { formatStreamTime, type TimelineMoment } from "@/lib/timeline";
import { cn } from "@/lib/utils";

const HIGHLIGHT_MS = 2000;

interface Props {
  moment: TimelineMoment;
  broadcastStartedAt: string | null;
  /** One of the moments picked on the hype graph. */
  selected?: boolean;
}

export function MomentCard({ moment, broadcastStartedAt, selected }: Props) {
  const version = `${moment.stream_time_end} ${moment.title}`;
  const [shown, setShown] = useState(version);
  const [updated, setUpdated] = useState(false);
  if (shown !== version) {
    setShown(version);
    setUpdated(true);
  }
  useEffect(() => {
    if (!updated) return;
    const timer = setTimeout(() => setUpdated(false), HIGHLIGHT_MS);
    return () => clearTimeout(timer);
  }, [updated, version]);

  const quote = moment.evidence[0]?.quote;
  return (
    <article
      data-moment-id={moment.id}
      data-updated={updated || undefined}
      data-selected={selected || undefined}
      className={cn(
        "space-y-2 rounded-lg border bg-card p-4 transition-colors duration-700",
        updated && "border-signal",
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
      <WatchLink moment={moment} broadcastStartedAt={broadcastStartedAt} />
    </article>
  );
}

function WatchLink({ moment, broadcastStartedAt }: Props) {
  if (!moment.deep_link) return null;
  return (
    <a
      href={moment.deep_link}
      target="_blank"
      rel="noreferrer"
      className="inline-block text-sm font-medium underline underline-offset-4"
      // "12 min ago" is older by the time the browser renders it than when the server did.
      suppressHydrationWarning
    >
      {linkLabel(moment.deep_link, moment.stream_time_start, broadcastStartedAt)}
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
