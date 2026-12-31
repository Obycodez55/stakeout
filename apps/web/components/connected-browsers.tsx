"use client";

import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";

import { errorMessage, unwrap } from "@/lib/api-error";
import { api } from "@/lib/browser-api";

export function ConnectedBrowsers() {
  const queries = useQueryClient();
  const { data, isError, hasNextPage, fetchNextPage } = useInfiniteQuery({
    queryKey: ["browsers"],
    queryFn: ({ pageParam }) =>
      unwrap(
        api.GET("/v1/browsers", { params: { query: { cursor: pageParam } } }),
        "Can't load your browsers.",
      ),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
  });
  const disconnect = useMutation({
    mutationFn: async (id: string) => {
      const { error, response } = await api.DELETE("/v1/browsers/{browser_id}", {
        params: { path: { browser_id: id } },
      });
      if (!response.ok) throw new Error(errorMessage(error));
    },
    onSettled: () => queries.invalidateQueries({ queryKey: ["browsers"] }),
  });

  if (!data) {
    return (
      <p className="text-muted-foreground">
        {isError ? "Can't load your browsers." : "Loading browsers…"}
      </p>
    );
  }
  const browsers = data.pages.flatMap((page) => page.items);
  if (!browsers.length) {
    return (
      <p className="text-muted-foreground">
        No browsers are connected. Click the Stakeout extension&apos;s icon to connect one.
      </p>
    );
  }
  return (
    <div className="space-y-2">
      <ul className="divide-y">
        {browsers.map((browser) => (
          <li key={browser.id} className="flex items-center justify-between gap-3 py-2">
            <div className="min-w-0">
              <p className="break-words">{browser.name}</p>
              <p className="text-sm text-muted-foreground">
                Connected {new Date(browser.created_at).toLocaleDateString()}
              </p>
            </div>
            <button
              type="button"
              aria-label={`Disconnect ${browser.name}`}
              disabled={disconnect.isPending}
              onClick={() => disconnect.mutate(browser.id)}
              className="min-h-11 cursor-pointer rounded-md border px-4 font-medium disabled:opacity-50"
            >
              Disconnect
            </button>
          </li>
        ))}
      </ul>
      {hasNextPage && (
        <button
          type="button"
          onClick={() => void fetchNextPage()}
          className="min-h-11 cursor-pointer rounded-md px-4 underline"
        >
          Show more
        </button>
      )}
      {disconnect.error && (
        <p role="alert" className="text-sm text-destructive">
          {disconnect.error.message}
        </p>
      )}
    </div>
  );
}
