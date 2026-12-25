"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Toggle } from "@/components/toggle";
import { useFollows } from "@/lib/account-queries";
import { disablePush, enablePush, pushState } from "@/lib/push";

const HOME_SCREEN = "Add to Home Screen to get alerts here";
const DISMISSED = "push-offer-dismissed";

function usePush() {
  const queries = useQueryClient();
  const { data: state } = useQuery({
    queryKey: ["push"],
    queryFn: pushState,
    staleTime: Infinity,
  });
  const change = useMutation({
    mutationFn: (on: boolean) => (on ? enablePush() : disablePush()),
    // Read again, the subscription would only be registered a second time.
    onSuccess: (_, on) => queries.setQueryData(["push"], on ? "on" : "off"),
  });
  return { state, change };
}

export function PushSwitch() {
  const { state, change } = usePush();

  if (!state) return null;
  if (state === "ios-install") return <p className="text-muted-foreground">{HOME_SCREEN}</p>;
  if (state === "unsupported") {
    return <p className="text-muted-foreground">This browser can&apos;t receive push alerts.</p>;
  }
  return (
    <div>
      <Toggle
        label="Push on this device"
        checked={state === "on"}
        disabled={change.isPending}
        onChange={(on) => change.mutate(on)}
      />
      {change.error && (
        <p role="alert" className="text-sm text-destructive">
          {change.error.message}
        </p>
      )}
    </div>
  );
}

/** Offers push on the stream the user has just followed, if it's their first. */
export function PushOffer({ streamId }: { streamId: string }) {
  const { state, change } = usePush();
  const { data: follows } = useFollows();
  const [dismissed, setDismissed] = useState(false);

  const first = follows?.items.length === 1 && follows.items[0].stream.id === streamId;
  if (!first || dismissed || (state !== "off" && state !== "ios-install")) return null;
  // Read only once there's something to show, which is never during the server render.
  if (localStorage.getItem(DISMISSED)) return null;

  function dismiss() {
    localStorage.setItem(DISMISSED, "1");
    setDismissed(true);
  }

  return (
    <aside className="space-y-3 rounded-lg border bg-card p-4">
      <p className="font-medium">Get alerts on this device?</p>
      {state === "ios-install" && <p className="text-muted-foreground">{HOME_SCREEN}</p>}
      {change.error && (
        <p role="alert" className="text-sm text-destructive">
          {change.error.message}
        </p>
      )}
      <div className="flex gap-2">
        {state === "off" && (
          <button
            type="button"
            disabled={change.isPending}
            onClick={() => change.mutate(true)}
            className="min-h-11 cursor-pointer rounded-md bg-primary px-4 font-medium text-primary-foreground disabled:opacity-50"
          >
            Turn on alerts
          </button>
        )}
        <button type="button" onClick={dismiss} className="min-h-11 cursor-pointer rounded-md px-4">
          Not now
        </button>
      </div>
    </aside>
  );
}
