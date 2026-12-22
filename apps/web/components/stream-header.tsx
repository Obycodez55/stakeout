"use client";

import type { components } from "@stakeout/api-client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { platformName, Status } from "@/components/stream-status";
import { triggersQuery } from "@/lib/account-queries";
import { errorMessage } from "@/lib/api-error";
import { api } from "@/lib/browser-api";

type Stream = components["schemas"]["StreamOut"];

export function StreamHeader({ stream, followed }: { stream: Stream; followed: boolean }) {
  const router = useRouter();
  const queries = useQueryClient();
  const [following, setFollowing] = useState(followed);
  const [losing, setLosing] = useState(0);
  const toggle = useMutation({
    mutationFn: async () => {
      const failed = `Couldn't ${following ? "unfollow" : "follow"} that stream. Try again in a moment.`;
      const request = following
        ? api.DELETE("/v1/follows/{stream_uuid}", { params: { path: { stream_uuid: stream.id } } })
        : api.POST("/v1/follows", { body: { url: stream.url } });
      const { data, error, response } = await request.catch(() => {
        throw new Error(failed);
      });
      // Already unfollowed somewhere else is what was asked for.
      if (!response.ok && !(following && response.status === 404)) {
        throw new Error(errorMessage(error, failed));
      }
      // A Twitch link names the channel, which may be on a later broadcast than this page's.
      const followed = !following && data && "stream" in data ? data.stream.id : stream.id;
      return { following: !following, streamId: followed };
    },
    onSuccess: (now) => {
      setLosing(0);
      void queries.invalidateQueries({ queryKey: ["follows"] });
      if (now.streamId !== stream.id) {
        router.push(`/streams/${now.streamId}`);
        return;
      }
      setFollowing(now.following);
      void queries.invalidateQueries({ queryKey: ["triggers", stream.id] });
      router.refresh();
    },
  });

  // Unfollowing deletes the triggers, so they're counted afresh before it happens.
  const count = useMutation({
    mutationFn: async () => {
      // Joining a read already under way would take on its retries.
      await queries.cancelQueries({ queryKey: ["triggers", stream.id] });
      const { items } = await queries
        .fetchQuery({ ...triggersQuery(stream.id), staleTime: 0, retry: false })
        .catch(() => {
          throw new Error("Couldn't unfollow that stream. Try again in a moment.");
        });
      return items.length;
    },
    onSuccess: (triggers) => (triggers ? setLosing(triggers) : toggle.mutate()),
  });
  const failed = toggle.error ?? count.error;

  function press() {
    toggle.reset();
    if (following) count.mutate();
    else toggle.mutate();
  }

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
          onClick={press}
          disabled={toggle.isPending || count.isPending || losing > 0}
          className="shrink-0 cursor-pointer rounded-md border border-input px-3 py-1.5 text-sm font-medium hover:bg-accent disabled:cursor-default disabled:opacity-50"
        >
          {following ? "Unfollow" : "Follow"}
        </button>
      </div>
      {losing > 0 && (
        <div role="group" aria-label="Confirm unfollow" className="space-y-2 text-sm">
          <p>Unfollowing deletes your {losing === 1 ? "1 trigger" : `${losing} triggers`}.</p>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => toggle.mutate()}
              disabled={toggle.isPending}
              className="min-h-11 cursor-pointer rounded-md border border-destructive px-3 font-medium text-destructive disabled:cursor-default disabled:opacity-50"
            >
              Unfollow and delete
            </button>
            <button
              type="button"
              onClick={() => setLosing(0)}
              className="min-h-11 cursor-pointer rounded-md border border-input px-3 font-medium hover:bg-accent"
            >
              Keep following
            </button>
          </div>
        </div>
      )}
      {failed && (
        <p role="alert" className="text-sm text-destructive">
          {failed.message}
        </p>
      )}
    </section>
  );
}
