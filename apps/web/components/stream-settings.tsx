"use client";

import type { components } from "@stakeout/api-client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useId, useRef } from "react";

import { Toggle } from "@/components/toggle";
import { useFollows, useMe } from "@/lib/account-queries";
import { errorMessage } from "@/lib/api-error";
import { api } from "@/lib/browser-api";

type FollowList = components["schemas"]["FollowList"];
type FollowPatch = components["schemas"]["FollowPatch"];
// The generated type requires defaulted fields; the API changes only what's sent.
type Changes = Partial<FollowPatch>;

const AUTO = { "no-triggers": null, on: true, off: false } as const;

/** The alert settings of a followed stream; nothing while it isn't followed. */
export function StreamSettings({ streamId }: { streamId: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useId();
  const queries = useQueryClient();
  const follow = useFollows().data?.items.find((item) => item.stream.id === streamId);
  const connected = useMe().data?.telegram_connected;

  const save = useMutation({
    mutationFn: async (changes: Changes) => {
      const { data, error } = await api.PATCH("/v1/follows/{stream_uuid}", {
        params: { path: { stream_uuid: streamId } },
        body: changes as FollowPatch,
      });
      if (!data) throw new Error(errorMessage(error));
    },
    onMutate: async (changes) => {
      await queries.cancelQueries({ queryKey: ["follows"] });
      const before = queries.getQueryData<FollowList>(["follows"]);
      queries.setQueryData<FollowList>(
        ["follows"],
        (list) =>
          list && {
            items: list.items.map((item) =>
              item.stream.id === streamId ? ({ ...item, ...changes } as typeof item) : item,
            ),
          },
      );
      return { before };
    },
    onError: (_error, _changes, context) => queries.setQueryData(["follows"], context?.before),
    onSettled: () => queries.invalidateQueries({ queryKey: ["follows"] }),
  });

  if (!follow) return null;
  const auto = follow.auto_alerts === null ? "no-triggers" : follow.auto_alerts ? "on" : "off";

  return (
    <>
      <button
        type="button"
        onClick={() => dialog.current?.showModal()}
        className="min-h-11 cursor-pointer rounded-md border px-4 text-sm font-medium"
      >
        Alert settings
      </button>
      <dialog
        ref={dialog}
        aria-labelledby={title}
        // A tap on the backdrop lands on the dialog itself.
        onClick={(event) => event.target === dialog.current && dialog.current.close()}
        className="mx-auto mt-auto mb-0 w-full max-w-md rounded-t-xl border bg-popover text-popover-foreground backdrop:bg-black/60 sm:mb-auto sm:rounded-xl"
      >
        <div className="space-y-4 p-4 pb-[max(1rem,env(safe-area-inset-bottom))]">
          <div className="flex items-center justify-between">
            <h2 id={title} className="text-lg font-semibold">
              Alert settings
            </h2>
            <button
              type="button"
              onClick={() => dialog.current?.close()}
              className="min-h-11 cursor-pointer rounded-md px-3 text-sm"
            >
              Done
            </button>
          </div>
          <label className="block space-y-1">
            <span>Automatic alerts</span>
            <select
              value={auto}
              onChange={(event) =>
                save.mutate({ auto_alerts: AUTO[event.target.value as keyof typeof AUTO] })
              }
              className="min-h-11 w-full rounded-md border bg-popover px-2"
            >
              <option value="no-triggers">Only while I have no triggers</option>
              <option value="on">On</option>
              <option value="off">Off</option>
            </select>
          </label>
          <Toggle
            label="Hype alerts"
            checked={follow.hype_alerts}
            onChange={(hype_alerts) => save.mutate({ hype_alerts })}
          />
          <fieldset>
            <legend className="text-sm text-muted-foreground">Send them to</legend>
            <Toggle label="Push" checked={follow.push} onChange={(push) => save.mutate({ push })} />
            <Toggle
              label="Telegram"
              checked={!!connected && follow.telegram}
              disabled={!connected}
              onChange={(telegram) => save.mutate({ telegram })}
            />
            {connected === false && (
              <Link href="/settings" className="text-sm underline">
                Connect Telegram
              </Link>
            )}
          </fieldset>
          {save.error && (
            <p role="alert" className="text-sm text-destructive">
              {save.error.message}
            </p>
          )}
        </div>
      </dialog>
    </>
  );
}
