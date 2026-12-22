import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { retryDelay, useStreamEvents } from "../lib/use-stream-events";
import { moment } from "./moments";

const server = vi.hoisted(() => ({
  requests: [] as Request[],
  respond: (() => new Response(null, { status: 500 })) as () => Response,
}));

vi.mock("@/lib/browser-api", () => ({
  tokens: {
    getToken: async () => "the-token",
    fetch: async (request: Request) => {
      server.requests.push(request);
      return server.respond();
    },
  },
}));

let send: (text: string) => void;
let end: () => void;

function open() {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      send = (text) => controller.enqueue(new TextEncoder().encode(text));
      end = () => controller.close();
    },
  });
  return new Response(body, { headers: { "Content-Type": "text/event-stream" } });
}

const tick = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms));
const event = (name: string, data: unknown, id: string) =>
  `event: ${name}\nid: ${id}\ndata: ${JSON.stringify(data)}\n\n`;

const handlers = { onMoment: vi.fn(), onHype: vi.fn(), onReload: vi.fn(), onStatus: vi.fn() };
const listen = () => renderHook(() => useStreamEvents("stream-1", handlers));

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(1);
  server.requests = [];
  server.respond = open;
  handlers.onMoment.mockClear();
  handlers.onReload.mockClear();
  handlers.onStatus.mockClear();
  handlers.onHype.mockClear();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

test("connects with the token and hands over moments, reloading once connected", async () => {
  listen();
  await tick();

  const [request] = server.requests;
  expect(request.url).toBe("http://localhost:8000/v1/streams/stream-1/events");
  expect(request.headers.get("Authorization")).toBe("Bearer the-token");
  expect(request.headers.get("Last-Event-ID")).toBeNull();
  expect(handlers.onReload).toHaveBeenCalledTimes(1);

  send("retry: 3000\n\n" + event("moment", moment("a", 10), "100-0"));
  await tick();

  expect(handlers.onMoment).toHaveBeenCalledWith(moment("a", 10));
});

test("resumes from the last event id after a drop, without reloading", async () => {
  listen();
  await tick();
  send("retry: 3000\n\n" + event("moment", moment("a", 10), "100-0"));
  await tick();
  end();
  await tick(1000);

  expect(server.requests).toHaveLength(2);
  expect(server.requests[1].headers.get("Last-Event-ID")).toBe("100-0");
  expect(handlers.onReload).toHaveBeenCalledTimes(1);
});

test("reloads again after a drop before any event arrived", async () => {
  listen();
  await tick();
  end();
  await tick(1000);

  expect(handlers.onReload).toHaveBeenCalledTimes(2);
});

test("reloads when the server says it can't resume", async () => {
  listen();
  await tick();
  send(event("moment", moment("a", 10), "100-0") + event("reset", {}, "200-0"));
  await tick();

  expect(handlers.onReload).toHaveBeenCalledTimes(2);
  end();
  await tick(1000);
  expect(server.requests[1].headers.get("Last-Event-ID")).toBe("200-0");
});

test("waits longer after each failure, and starts over once connected", async () => {
  server.respond = () => new Response(null, { status: 503 });
  listen();
  await tick();

  await tick(999);
  expect(server.requests).toHaveLength(1);
  await tick(1);
  expect(server.requests).toHaveLength(2);
  await tick(1999);
  expect(server.requests).toHaveLength(2);
  server.respond = open;
  await tick(1);
  expect(server.requests).toHaveLength(3);
  end();
  await tick(1000);
  expect(server.requests).toHaveLength(4);
});

test("closes the connection when the page goes away", async () => {
  const { unmount } = listen();
  await tick();
  unmount();
  await tick(60_000);

  expect(server.requests).toHaveLength(1);
  expect(server.requests[0].signal.aborted).toBe(true);
});

test("the wait doubles up to 30 seconds, spread out by jitter", () => {
  expect([0, 1, 2, 5, 20].map((n) => retryDelay(n, 1))).toEqual([1000, 2000, 4000, 30_000, 30_000]);
  expect(retryDelay(3, 0)).toBe(4000);
});

test("says when the stream's status changes", async () => {
  listen();
  await tick();

  send(event("status", { status: "ended" }, "101-0"));
  await tick();

  expect(handlers.onStatus).toHaveBeenCalledTimes(1);
});

test("hands over hype points", async () => {
  listen();
  await tick();
  const point = { window_start: 10, window_end: 20, score: 70 };

  send(event("hype", point, "102-0"));
  await tick();

  expect(handlers.onHype).toHaveBeenCalledWith(point);
});

test("stops when told a newer connection took its place, until the tab is used again", async () => {
  listen();
  await tick();
  send(event("moment", moment("a", 10), "100-0") + "event: evicted\ndata: {}\n\n");
  end();
  await tick(60_000);
  expect(server.requests).toHaveLength(1);

  document.dispatchEvent(new Event("visibilitychange"));
  await tick();

  expect(server.requests).toHaveLength(2);
  expect(server.requests[1].headers.get("Last-Event-ID")).toBe("100-0");
});
