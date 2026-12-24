"use client";

import type { components } from "@stakeout/api-client";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { clsx } from "clsx";
import { useEffect, useRef, useState, type FormEvent } from "react";

import {
  buttonStyle,
  MAX_TRIGGER_LENGTH,
  TriggerItem,
  type TriggerList,
} from "@/components/trigger-item";
import { triggersQuery, useFollows, useUpdateFollow } from "@/lib/account-queries";
import { unwrap } from "@/lib/api-error";
import { api } from "@/lib/browser-api";

interface Props {
  streamId: string;
  follows?: components["schemas"]["FollowList"];
}

/** The triggers of a followed stream; nothing while it isn't followed. */
export function TriggersPanel({ streamId, follows }: Props) {
  const follow = useFollows(follows).data?.items.find((item) => item.stream.id === streamId);
  return follow ? <Panel streamId={streamId} hype={follow.hype_alerts} /> : null;
}

function Panel({ streamId, hype }: { streamId: string; hype: boolean }) {
  const queries = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [text, setText] = useState("");
  const triggers = useQuery(triggersQuery(streamId));
  const updateFollow = useUpdateFollow(streamId);

  useEffect(() => {
    if (window.location.hash === "#new-trigger") input.current?.focus();
  }, []);

  const add = useMutation({
    mutationFn: (wanted: string) =>
      unwrap(
        api.POST("/v1/streams/{stream_uuid}/triggers", {
          params: { path: { stream_uuid: streamId } },
          body: { text: wanted },
        }),
        "Couldn't add that trigger. Try again in a moment.",
        "Something went wrong.",
      ),
    onSuccess: (draft) => {
      setText("");
      queries.setQueryData<TriggerList>(["triggers", streamId], (list) => ({
        items: [...(list?.items.filter((item) => item.id !== draft.id) ?? []), draft],
      }));
    },
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    const wanted = text.trim();
    if (wanted && !add.isPending) add.mutate(wanted);
  }

  return (
    <section aria-labelledby="triggers-title" className="space-y-3">
      <h2 id="triggers-title" className="text-lg font-semibold">
        Triggers
      </h2>
      <form onSubmit={submit} className="flex gap-2">
        <input
          ref={input}
          id="new-trigger"
          aria-label="New trigger"
          placeholder="Tell me when…"
          maxLength={MAX_TRIGGER_LENGTH}
          value={text}
          onChange={(event) => setText(event.target.value)}
          className="min-w-0 flex-1 rounded-md border border-input bg-transparent px-3 py-2"
        />
        <button
          type="submit"
          disabled={add.isPending}
          className="min-h-11 shrink-0 cursor-pointer rounded-md bg-primary px-4 font-medium text-primary-foreground disabled:cursor-default disabled:opacity-50"
        >
          Add trigger
        </button>
      </form>
      <div aria-live="polite">
        {add.isPending && <p className="text-sm text-muted-foreground">Reading your trigger…</p>}
      </div>
      {add.isError && (
        <p role="alert" className="text-sm text-destructive">
          {add.error.message}
        </p>
      )}
      <button
        type="button"
        aria-pressed={hype}
        onClick={() => updateFollow.mutate({ hype_alerts: !hype })}
        className={clsx(buttonStyle, "rounded-full", hype && "border-primary bg-accent")}
      >
        <span aria-hidden="true">{hype ? "✓ " : "+ "}</span>
        When it gets exciting
      </button>
      {updateFollow.isError && (
        <p role="alert" className="text-sm text-destructive">
          {updateFollow.error.message}
        </p>
      )}
      {triggers.isError && !triggers.data && (
        <p className="text-sm text-muted-foreground">Can&apos;t load your triggers.</p>
      )}
      {!!triggers.data?.items.length && (
        <ul aria-label="Your triggers" className="space-y-2">
          {triggers.data.items.map((trigger) => (
            <TriggerItem key={trigger.id} streamId={streamId} trigger={trigger} />
          ))}
        </ul>
      )}
    </section>
  );
}
