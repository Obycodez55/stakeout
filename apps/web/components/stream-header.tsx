"use client";

import type { components } from "@stakeout/api-client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { platformName, Status } from "@/components/stream-status";
import { errorMessage } from "@/lib/api-error";
import { api } from "@/lib/browser-api";

type Stream = components["schemas"]["StreamOut"];

export function StreamHeader({ stream, followed }: { stream: Stream; followed: boolean }) {
  const router = useRouter();
  const queries = useQueryClient();
  const [following, setFollowing] = useState(followed);
  const toggle = useMutation({
    mutationFn: async () => {
      const failed = `Couldn't ${following ? "unfollow" : "follow"} that stream. Try again in a moment.`;
      const request = following
        ? api.DELETE("/v1/follows/{stream_uuid}", { params: { path: { stream_uuid: stream.id } } })
        : api.POST("/v1/follows", { body: { url: stream.url } });
      const { error, response } = await request.catch(() => {
        throw new Error(failed);
      });
      // Already unfollowed somewhere else is what was asked for.
      if (!response.ok && !(following && response.status === 404)) {
        throw new Error(errorMessage(error, failed));
      }
      return !following;
    },
    onSuccess: (now) => {
      setFollowing(now);
      void queries.invalidateQueries({ queryKey: ["follows"] });
      router.refresh();
    },
  });

  return (
    <section aria-label="Stream" className="space-y-2">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <h1 className="text-xl font-semibold break-words">{stream.title ?? stream.url}</h1>
          <div className="flex items-center gap-3 text-sm text-muted-foreground">
            {platformName(stream.platform)}
            <Status status={stream.status} />
          </div>
        </div>
        <button
          type="button"
          onClick={() => toggle.mutate()}
          disabled={toggle.isPending}
          className="shrink-0 cursor-pointer rounded-md border border-input px-3 py-1.5 text-sm font-medium hover:bg-accent disabled:cursor-default disabled:opacity-50"
        >
          {following ? "Unfollow" : "Follow"}
        </button>
      </div>
      {toggle.isError && (
        <p role="alert" className="text-sm text-destructive">
          {toggle.error.message}
        </p>
      )}
    </section>
  );
}
