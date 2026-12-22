"use client";

import { EventSource } from "eventsource";
import { useEffect, useEffectEvent } from "react";

import { apiUrl } from "./api-url";
import { tokens } from "./browser-api";
import type { HypePoint } from "./hype";
import type { MomentEvent } from "./timeline";

export function retryDelay(failures: number, random = Math.random()): number {
  const wait = Math.min(1000 * 2 ** failures, 30_000);
  return wait * (0.5 + random / 2);
}

interface Handlers {
  onMoment: (moment: MomentEvent) => void;
  onHype: (point: HypePoint) => void;
  /** Events may have been missed: read the stream's data again over REST. */
  onReload: () => void;
  onStatus: () => void;
}

export function useStreamEvents(streamId: string, handlers: Handlers) {
  const { onMoment, onHype, onReload, onStatus } = handlers;
  const moment = useEffectEvent(onMoment);
  const hype = useEffectEvent(onHype);
  const reload = useEffectEvent(onReload);
  const status = useEffectEvent(onStatus);

  useEffect(() => {
    let source: EventSource;
    let timer: ReturnType<typeof setTimeout>;
    let lastEventId = "";
    let failures = 0;

    function comeBack() {
      if (document.visibilityState !== "visible") return;
      stopWaiting();
      connect();
    }
    function stopWaiting() {
      document.removeEventListener("visibilitychange", comeBack);
      window.removeEventListener("focus", comeBack);
    }

    function connect() {
      source = new EventSource(`${apiUrl()}/v1/streams/${streamId}/events`, {
        fetch: async (url, init) => {
          const headers = new Headers(init.headers);
          headers.set("Authorization", `Bearer ${await tokens.getToken()}`);
          if (lastEventId) headers.set("Last-Event-ID", lastEventId);
          return tokens.fetch(new Request(url, { ...init, headers } as RequestInit));
        },
      });
      source.onopen = () => {
        failures = 0;
        if (!lastEventId) reload();
      };
      const on = (name: string, handle?: (data: string) => void) =>
        source.addEventListener(name, (event) => {
          lastEventId = event.lastEventId;
          handle?.(event.data);
        });
      on("moment", (data) => moment(JSON.parse(data)));
      on("reset", () => reload());
      on("status", () => status());
      on("hype", (data) => hype(JSON.parse(data)));
      // Another tab took this one's place, and reconnecting now would take a third one's.
      source.addEventListener("evicted", () => {
        source.close();
        document.addEventListener("visibilitychange", comeBack);
        window.addEventListener("focus", comeBack);
      });
      // Its own retry is a fixed wait; a new source lets the wait grow.
      source.onerror = () => {
        source.close();
        timer = setTimeout(connect, retryDelay(failures++));
      };
    }

    connect();
    return () => {
      clearTimeout(timer);
      stopWaiting();
      source.close();
    };
  }, [streamId]);
}
