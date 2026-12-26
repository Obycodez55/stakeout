"use client";

import type { components } from "@stakeout/api-client";
import { useQuery } from "@tanstack/react-query";

import { WatchLink } from "@/components/moment-card";
import { api } from "@/lib/browser-api";
import { formatStreamTime } from "@/lib/timeline";

const ALERTS_SHOWN = 20;
const REFRESH_MS = 30_000;

interface Props {
  streamId: string;
  broadcastStartedAt: string | null;
  initial?: components["schemas"]["AlertList"];
}

export function YourAlerts({ streamId, broadcastStartedAt, initial }: Props) {
  const { data, isError } = useQuery({
    queryKey: ["alerts", streamId],
    queryFn: async () => {
      const { data, response } = await api.GET("/v1/alerts", {
        params: { query: { stream_id: streamId, limit: ALERTS_SHOWN } },
      });
      if (!data) throw new Error(`Couldn't load alerts (${response.status})`);
      return data;
    },
    initialData: initial,
    staleTime: REFRESH_MS,
    refetchInterval: REFRESH_MS,
  });

  return (
    <section aria-labelledby="alerts-title" className="space-y-3">
      <h2 id="alerts-title" className="text-lg font-semibold">
        Your alerts
      </h2>
      {!data ? (
        <p className="text-sm text-muted-foreground">
          {isError ? "Can't load your alerts." : "Loading alerts…"}
        </p>
      ) : !data.items.length ? (
        <p className="text-sm text-muted-foreground">No alerts yet.</p>
      ) : (
        // Its own scroll, so a long list doesn't push the moments off the page.
        <ol className="max-h-80 space-y-2 overflow-y-auto">
          {data.items.map((alert) => (
            <li key={alert.id} className="space-y-1 rounded-lg border bg-card p-3">
              <p className="flex items-center gap-2 text-sm text-muted-foreground">
                <span className="font-mono tabular-nums">
                  {formatStreamTime(alert.stream_time)}
                </span>
                {alert.quiet && (
                  <span className="ml-auto rounded-full border px-2 text-xs">sent quietly</span>
                )}
              </p>
              <h3 className="font-medium break-words">{alert.title}</h3>
              {alert.context && <p className="text-sm break-words">{alert.context}</p>}
              {alert.quote && (
                <blockquote className="border-l-2 pl-3 text-sm break-words text-muted-foreground">
                  {alert.quote}
                </blockquote>
              )}
              {alert.deep_link && (
                <WatchLink
                  link={alert.deep_link}
                  streamTime={alert.stream_time}
                  broadcastStartedAt={broadcastStartedAt}
                />
              )}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
