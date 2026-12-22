// @vitest-environment node
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { runInNewContext } from "node:vm";

import { beforeEach, expect, test, vi } from "vitest";

const source = readFileSync(fileURLToPath(new URL("../public/sw.js", import.meta.url))).toString();

type Listener = (event: Record<string, unknown>) => void;

const ORIGIN = "https://app.example";
const ALERT = {
  alert_id: "alert-1",
  stream_id: "stream-1",
  title: "Goal!",
  body: "Cup match\n1:02:13",
  url: "https://www.youtube.com/watch?v=abc&t=3703s",
};

let listeners: Record<string, Listener>;
let shown: unknown[][];
let windows: { url: string; focus: ReturnType<typeof vi.fn> }[];
let opened: string[];

beforeEach(() => {
  listeners = {};
  shown = [];
  windows = [];
  opened = [];
  runInNewContext(source, {
    self: {
      addEventListener: (type: string, listener: Listener) => (listeners[type] = listener),
      location: { origin: ORIGIN },
      registration: {
        showNotification: async (...args: unknown[]) => void shown.push(args),
      },
      clients: {
        matchAll: async () => windows,
        openWindow: async (url: string) => void opened.push(url),
      },
    },
    URL,
  });
});

async function dispatch(type: string, event: Record<string, unknown>) {
  let done: unknown;
  listeners[type]({ ...event, waitUntil: (work: unknown) => (done = work) });
  await done;
}

async function click(data: unknown) {
  const close = vi.fn();
  await dispatch("notificationclick", { notification: { data, close } });
  expect(close).toHaveBeenCalledOnce();
}

test("a push shows the alert, replacing an earlier notification of the same alert", async () => {
  await dispatch("push", { data: { json: () => ALERT } });

  expect(JSON.parse(JSON.stringify(shown))).toEqual([
    [
      "Goal!",
      {
        body: "Cup match\n1:02:13",
        tag: "alert-1",
        icon: "/icons/icon-192.png",
        data: { url: ALERT.url, stream_id: "stream-1" },
      },
    ],
  ]);
});

test("clicking opens the deep link", async () => {
  await click({ url: ALERT.url, stream_id: "stream-1" });

  expect(opened).toEqual([ALERT.url]);
});

test("clicking an alert with no deep link opens the stream page", async () => {
  await click({ url: null, stream_id: "stream-1" });

  expect(opened).toEqual([`${ORIGIN}/streams/stream-1`]);
});

test("clicking focuses a window already showing the page", async () => {
  windows = [
    { url: `${ORIGIN}/`, focus: vi.fn() },
    { url: `${ORIGIN}/streams/stream-1`, focus: vi.fn() },
  ];

  await click({ url: null, stream_id: "stream-1" });

  expect(windows[1].focus).toHaveBeenCalledOnce();
  expect(windows[0].focus).not.toHaveBeenCalled();
  expect(opened).toEqual([]);
});

test("clicking focuses a stream page opened at one of its sections", async () => {
  windows = [{ url: `${ORIGIN}/streams/stream-1#new-trigger`, focus: vi.fn() }];

  await click({ url: null, stream_id: "stream-1" });

  expect(windows[0].focus).toHaveBeenCalledOnce();
  expect(opened).toEqual([]);
});
