"use client";

import type { components } from "@stakeout/api-client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, type FormEvent, type ReactNode } from "react";

import { platformName, Status } from "@/components/stream-status";
import { errorMessage } from "@/lib/api-error";
import { api } from "@/lib/browser-api";

type Preview = components["schemas"]["StreamPreview"];

const UNCHECKED = "Can't check that link right now. Try again in a moment.";

const button =
  "shrink-0 cursor-pointer rounded-md bg-primary px-4 py-2 font-medium text-primary-foreground disabled:cursor-default disabled:opacity-50";

export function AddStream() {
  const [url, setUrl] = useState("");
  const preview = useMutation({
    mutationFn: async (link: string) => {
      const { data, error } = await api
        .POST("/v1/streams/preview", { body: { url: link } })
        .catch(() => {
          throw new Error(UNCHECKED);
        });
      if (!data) throw new Error(errorMessage(error, UNCHECKED));
      return data;
    },
  });

  function check(link: string) {
    if (link) preview.mutate(link);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    check(url.trim());
  }

  return (
    <div className="space-y-3">
      <form onSubmit={submit} className="flex gap-2">
        <input
          type="url"
          inputMode="url"
          aria-label="Stream link"
          placeholder="Paste a stream link"
          value={url}
          onChange={(event) => setUrl(event.target.value)}
          onPaste={(event) => {
            const link = event.clipboardData.getData("text").trim();
            if (!link.startsWith("http")) return;
            event.preventDefault();
            setUrl(link);
            check(link);
          }}
          className="min-w-0 flex-1 rounded-md border border-input bg-transparent px-3 py-2"
        />
        <button type="submit" disabled={preview.isPending} className={button}>
          Check
        </button>
      </form>
      <div aria-live="polite">
        {preview.isPending && <p className="text-muted-foreground">Checking the link…</p>}
        {preview.isError && (
          <Card>
            <p className="text-sm">{preview.error.message}</p>
          </Card>
        )}
        {preview.isSuccess && (
          <PreviewCard key={preview.submittedAt} url={preview.variables} preview={preview.data} />
        )}
      </div>
    </div>
  );
}

function Card({ children }: { children: ReactNode }) {
  return (
    <section aria-label="Stream preview" className="space-y-3 rounded-lg border bg-card p-4">
      {children}
    </section>
  );
}

function PreviewCard({ url, preview }: { url: string; preview: Preview }) {
  const router = useRouter();
  const queries = useQueryClient();
  const follow = useMutation({
    mutationFn: async () => {
      const failed = "Couldn't follow that stream. Try again in a moment.";
      const { data, error } = await api.POST("/v1/follows", { body: { url } }).catch(() => {
        throw new Error(failed);
      });
      if (!data) throw new Error(errorMessage(error, failed));
      return data;
    },
    onSuccess: ({ stream }) => {
      void queries.invalidateQueries({ queryKey: ["follows"] });
      router.push(`/streams/${stream.id}#new-trigger`);
    },
  });

  const { stream, live } = preview;
  const platform = platformName(preview.platform);
  const blocked = !live
    ? "This stream isn't live right now. Paste it again once it starts."
    : !preview.capture_enabled
      ? `Capture is turned off for ${platform} right now.`
      : null;

  return (
    <Card>
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <p className="font-medium break-words">{preview.title ?? url}</p>
          <p className="text-sm text-muted-foreground">
            {platform} · {followers(stream?.followers ?? 0)}
          </p>
        </div>
        <Status status={live ? "live" : "offline"} />
      </div>
      {blocked && <p className="text-sm">{blocked}</p>}
      {stream?.following ? (
        <Link href={`/streams/${stream.id}`} className={`inline-block ${button}`}>
          Open stream
        </Link>
      ) : (
        !blocked && (
          <button
            type="button"
            onClick={() => follow.mutate()}
            disabled={follow.isPending || follow.isSuccess}
            className={button}
          >
            {follow.isPending || follow.isSuccess ? "Following…" : "Follow"}
          </button>
        )
      )}
      {follow.isError && (
        <p role="alert" className="text-sm text-destructive">
          {follow.error.message}
        </p>
      )}
    </Card>
  );
}

function followers(count: number) {
  if (count === 0) return "Nobody follows this yet";
  return count === 1 ? "1 person follows this" : `${count} people follow this`;
}
