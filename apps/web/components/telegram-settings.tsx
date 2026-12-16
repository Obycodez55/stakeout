"use client";

import type { components } from "@stakeout/api-client";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { useMe } from "@/lib/account-queries";
import { errorMessage } from "@/lib/api-error";
import { api } from "@/lib/browser-api";

export function TelegramSettings({ initial }: { initial?: components["schemas"]["Me"] }) {
  const queries = useQueryClient();
  const { data: me } = useMe(initial);
  const connect = useMutation({
    mutationFn: async (tab: Window | null) => {
      const { data, error } = await api.POST("/v1/telegram/link");
      if (!data) {
        tab?.close();
        throw new Error(errorMessage(error));
      }
      if (tab) tab.location.href = data.url;
      else window.location.assign(data.url);
    },
  });
  const disconnect = useMutation({
    mutationFn: async () => {
      const { error, response } = await api.DELETE("/v1/telegram");
      if (!response.ok) throw new Error(errorMessage(error));
    },
    onSettled: () => queries.invalidateQueries({ queryKey: ["me"] }),
  });

  if (!me) return <p className="text-muted-foreground">Can&apos;t load your Telegram link.</p>;
  const error = connect.error ?? disconnect.error;

  function open() {
    // The tab is opened within the tap: after waiting for the link it would be blocked.
    const tab = window.open("", "_blank");
    if (tab) tab.opener = null;
    connect.mutate(tab);
  }

  return (
    <div className="space-y-2">
      <p className="text-muted-foreground">
        {me.telegram_connected
          ? "Connected. Alerts also arrive in Telegram."
          : "Get alerts in Telegram too. Press Start in the chat that opens."}
      </p>
      <button
        type="button"
        disabled={connect.isPending || disconnect.isPending}
        onClick={() => (me.telegram_connected ? disconnect.mutate() : open())}
        className="min-h-11 cursor-pointer rounded-md border px-4 font-medium disabled:opacity-50"
      >
        {me.telegram_connected ? "Disconnect Telegram" : "Connect Telegram"}
      </button>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error.message}
        </p>
      )}
    </div>
  );
}
