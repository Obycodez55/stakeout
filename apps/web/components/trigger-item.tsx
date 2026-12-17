"use client";

import type { components } from "@stakeout/api-client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";

import { errorMessage } from "@/lib/api-error";
import { api } from "@/lib/browser-api";

type Trigger = components["schemas"]["TriggerOut"];
type Changes = components["schemas"]["TriggerPatch"];
export type TriggerList = components["schemas"]["TriggerList"];

export const buttonStyle =
  "min-h-11 cursor-pointer rounded-md border border-input px-3 text-sm font-medium hover:bg-accent disabled:cursor-default disabled:opacity-50";

const FAILED = "Couldn't change that trigger. Try again in a moment.";

const STATUS_LABELS: Record<string, string> = {
  draft: "Not saved yet",
  active: "Active",
  paused: "Paused",
  fired: "Fired",
  expired: "Stream ended",
};

export function TriggerItem({ streamId, trigger }: { streamId: string; trigger: Trigger }) {
  const queries = useQueryClient();
  const [editing, setEditing] = useState<string | null>(null);
  const [kind, setKind] = useState(trigger.kind);
  const { summary, keywords } = trigger.compiled as { summary?: string; keywords?: string[] };
  const path = { trigger_id: trigger.id };
  const reload = () => queries.invalidateQueries({ queryKey: ["triggers", streamId] });

  const change = useMutation({
    mutationFn: async (changes: Changes) => {
      const { data, error } = await api
        .PATCH("/v1/triggers/{trigger_id}", { params: { path }, body: changes })
        .catch(() => {
          throw new Error(FAILED);
        });
      if (!data) throw new Error(errorMessage(error, FAILED));
      return data;
    },
    onSuccess: (changed) => {
      setEditing(null);
      setKind(changed.kind);
      queries.setQueryData<TriggerList>(
        ["triggers", streamId],
        (list) =>
          list && { items: list.items.map((item) => (item.id === changed.id ? changed : item)) },
      );
    },
    // A refusal can mean it changed somewhere else.
    onError: reload,
  });

  const remove = useMutation({
    mutationFn: async () => {
      const { error, response } = await api
        .DELETE("/v1/triggers/{trigger_id}", { params: { path } })
        .catch(() => {
          throw new Error(FAILED);
        });
      if (!response.ok && response.status !== 404) throw new Error(errorMessage(error, FAILED));
    },
    onSuccess: reload,
  });

  const busy = change.isPending || remove.isPending;
  const failed = change.error ?? remove.error;
  const draft = trigger.status === "draft";
  const editable = draft || trigger.status === "active" || trigger.status === "paused";

  function update(event: FormEvent) {
    event.preventDefault();
    const wanted = editing?.trim();
    if (!wanted || busy) return;
    if (wanted === trigger.text) setEditing(null);
    else change.mutate({ text: wanted });
  }

  return (
    <li className="space-y-2 rounded-lg border bg-card p-4">
      {editing === null ? (
        <div>
          <p className="font-medium break-words">{trigger.text}</p>
          <p className="text-sm text-muted-foreground">
            {STATUS_LABELS[trigger.status] ?? trigger.status}
            {!draft && ` · ${trigger.kind === "repeating" ? "Every time" : "Once"}`}
          </p>
        </div>
      ) : (
        <form onSubmit={update} className="flex flex-wrap gap-2">
          <input
            aria-label="Trigger text"
            maxLength={300}
            autoFocus
            value={editing}
            onChange={(event) => setEditing(event.target.value)}
            className="min-w-0 basis-full rounded-md border border-input bg-transparent px-3 py-2"
          />
          <button type="submit" disabled={busy} className={buttonStyle}>
            {change.isPending ? "Reading…" : "Update"}
          </button>
          <button
            type="button"
            onClick={() => {
              setEditing(null);
              change.reset();
            }}
            className={buttonStyle}
          >
            Cancel
          </button>
        </form>
      )}
      {draft && editing === null && (
        <div className="space-y-2">
          <p className="text-sm break-words">{summary}</p>
          {!!keywords?.length && (
            <p className="text-sm break-words text-muted-foreground">
              Listening for: {keywords.join(", ")}
            </p>
          )}
          <label className="flex items-center gap-2 text-sm">
            Alert me
            <select
              value={kind}
              onChange={(event) => setKind(event.target.value)}
              className="min-h-11 rounded-md border border-input bg-popover px-2"
            >
              <option value="one_shot">Once</option>
              <option value="repeating">Every time</option>
            </select>
          </label>
        </div>
      )}
      {editing === null && (
        <div className="flex flex-wrap gap-2">
          {draft && (
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                change.mutate({ status: "active", kind: kind as NonNullable<Changes["kind"]> })
              }
              className={buttonStyle}
            >
              Save
            </button>
          )}
          {(trigger.status === "active" || trigger.status === "paused") && (
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                change.mutate({ status: trigger.status === "active" ? "paused" : "active" })
              }
              className={buttonStyle}
            >
              {trigger.status === "active" ? "Pause" : "Resume"}
            </button>
          )}
          {editable && (
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                change.reset();
                setEditing(trigger.text);
              }}
              className={buttonStyle}
            >
              Edit
            </button>
          )}
          <button
            type="button"
            disabled={busy}
            onClick={() => remove.mutate()}
            className={buttonStyle}
          >
            Delete
          </button>
        </div>
      )}
      {failed && (
        <p role="alert" className="text-sm text-destructive">
          {failed.message}
        </p>
      )}
    </li>
  );
}
