"use client";

import type { components } from "@stakeout/api-client";
import { useQuery } from "@tanstack/react-query";

import { api } from "@/lib/browser-api";

type FollowList = components["schemas"]["FollowList"];

export function FollowsList({ initial }: { initial?: FollowList }) {
  const { data } = useQuery({
    queryKey: ["follows"],
    queryFn: async () => {
      const { data, response } = await api.GET("/v1/follows");
      if (!data) throw new Error(`Couldn't load follows (${response.status})`);
      return data;
    },
    initialData: initial,
  });

  if (!data) return <p className="text-muted-foreground">Can&apos;t load your streams.</p>;
  if (!data.items.length) {
    return <p className="text-muted-foreground">You don&apos;t follow any streams yet.</p>;
  }

  const liveFirst = data.items.toSorted(
    (a, b) => Number(b.stream.status === "live") - Number(a.stream.status === "live"),
  );
  return (
    <ul aria-label="Followed streams" className="space-y-2">
      {liveFirst.map(({ id, stream }) => (
        <li key={id} className="flex items-center gap-3 rounded-lg border bg-card p-4">
          <div className="min-w-0 flex-1">
            <p className="font-medium break-words">{stream.title ?? stream.url}</p>
            <p className="text-sm text-muted-foreground">
              {PLATFORMS[stream.platform] ?? stream.platform}
            </p>
          </div>
          <Status status={stream.status} />
        </li>
      ))}
    </ul>
  );
}

const PLATFORMS: Record<string, string> = { youtube: "YouTube", twitch: "Twitch", hls: "HLS" };

const STOPPED: Record<string, string> = {
  error: "Capture failed",
  capture_disabled: "Not capturing",
};

function Status({ status }: { status: string }) {
  if (status === "live") {
    return (
      <span className="flex shrink-0 items-center gap-1.5 text-sm font-medium text-signal">
        <span aria-hidden className="size-2 rounded-full bg-signal" />
        Live
      </span>
    );
  }
  return (
    <span className="shrink-0 text-sm text-muted-foreground">{STOPPED[status] ?? "Ended"}</span>
  );
}
