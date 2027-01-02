import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { Link, type Token } from "../lib/link";
import { SoundMemory } from "../lib/memory";

class FakeSocket {
  static all: FakeSocket[] = [];
  sent: (string | Uint8Array)[] = [];
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;

  constructor() {
    FakeSocket.all.push(this);
  }
  send(data: string | Uint8Array) {
    this.sent.push(data);
  }
  close() {
    this.closed = true;
  }
  say(message: object) {
    this.onmessage!({ data: JSON.stringify(message) });
  }
  drop(code = 1006) {
    this.onclose!({ code });
  }
  /** The messages sent, audio chunks as their header fields. */
  read() {
    return this.sent.map((data) => {
      if (typeof data === "string") return JSON.parse(data);
      const view = new DataView(data.buffer, data.byteOffset);
      return {
        type: "chunk",
        version: data[0],
        capture_id: [...data.subarray(1, 17)].map((b) => b.toString(16).padStart(2, "0")).join(""),
        seq: view.getUint32(17),
        samples: view.getUint32(21),
        audio: [...data.subarray(25)],
      };
    });
  }
}

const CAPTURE = "01a2b3c4-0000-7000-8000-00000000abcd";
const HEX = CAPTURE.replaceAll("-", "");

let token: () => Promise<Token>;
let link: Link;
let memory: SoundMemory;
let connected: boolean[];
let stopped: string[];
let acked: number;

const socket = () => FakeSocket.all.at(-1)!;
const settle = () => vi.advanceTimersByTimeAsync(0);
const types = () =>
  socket()
    .read()
    .map((message) => message.type);

beforeEach(() => {
  vi.useFakeTimers({ now: 0 });
  FakeSocket.all = [];
  connected = [];
  stopped = [];
  acked = 0;
  token = async () => ({ token: "a-token", expiresAt: Date.now() + 600_000 });
  link = new Link({
    connect: () => new FakeSocket(),
    token: () => token(),
    encode: async (pcm) => new Uint8Array([pcm[0]!]),
    connected: (value) => connected.push(value),
    acked: () => (acked += 1),
    stopped: (reason) => stopped.push(reason),
    idle: () => {},
  });
  memory = new SoundMemory(() => Date.now());
  memory.report(true);
});

afterEach(() => vi.useRealTimers());

const ready = () => ({ type: "ready", expires_at: new Date(Date.now() + 600_000).toISOString() });

async function open() {
  await settle();
  socket().onopen!();
  await settle();
  socket().say(ready());
  await settle();
}

async function watching() {
  link.watch("yt:abc", memory);
  await open();
  socket().say({ type: "capture", stream_id: "yt:abc", capture_id: CAPTURE });
  await settle();
}

/** Adds a whole chunk filled with `value` and hands it to the link. */
async function chunk(value: number) {
  memory.push(new Int16Array(80_000).fill(value));
  memory.report(true);
  link.send();
  await settle();
}

const ack = (seq: number) => socket().say({ type: "ack", capture_id: CAPTURE, seq });

test("signs in, asks for the stream and sends each chunk with its header", async () => {
  await watching();
  await chunk(5);

  expect(socket().read()).toEqual([
    { type: "auth", token: "a-token" },
    { type: "start", stream_id: "yt:abc" },
    { type: "chunk", version: 1, capture_id: HEX, seq: 0, samples: 80_000, audio: [5] },
  ]);
  expect(connected).toEqual([true]);
  ack(0);
  expect(acked).toBe(1);
  expect(memory.unanswered()).toEqual([]);
});

test("reconnects from 1 s up to 30 s, and sends what wasn't acknowledged again", async () => {
  await watching();
  await chunk(5);
  await chunk(6);
  ack(0);
  socket().drop();
  expect(connected).toEqual([true, false]);

  const waits = [1, 2, 4, 8, 16, 30, 30];
  for (const [i, seconds] of waits.entries()) {
    await vi.advanceTimersByTimeAsync(seconds * 1000 - 1);
    expect(FakeSocket.all).toHaveLength(i + 1);
    await vi.advanceTimersByTimeAsync(1);
    expect(FakeSocket.all).toHaveLength(i + 2);
    if (i < waits.length - 1) socket().drop();
  }
  await open();

  // the chunk names its session, so there is nothing to ask for again
  expect(socket().read().slice(1)).toMatchObject([{ type: "chunk", capture_id: HEX, seq: 1 }]);
  socket().drop();
  await vi.advanceTimersByTimeAsync(1000);
  expect(FakeSocket.all).toHaveLength(waits.length + 2);
});

test("renews the token a minute before it expires", async () => {
  await watching();
  token = async () => ({ token: "a-newer-token", expiresAt: Date.now() + 600_000 });

  for (let i = 0; i < 54; i++) {
    await vi.advanceTimersByTimeAsync(10_000);
    socket().say({ type: "unknown" });
  }

  expect(socket().read().at(-1)).toEqual({ type: "auth", token: "a-newer-token" });
  expect(FakeSocket.all).toHaveLength(1);
});

test("gives up on a connection that stops answering", async () => {
  await watching();
  await chunk(5);

  await vi.advanceTimersByTimeAsync(25_000);

  expect(FakeSocket.all[0]!.closed).toBe(true);
  expect(FakeSocket.all.length).toBeGreaterThan(1);
});

test("going offline drops the connection at once", async () => {
  await watching();

  link.offline();

  expect(socket().closed).toBe(true);
  expect(connected).toEqual([true, false]);
});

test("stopping sends the last chunks, then stop, and closes once the server ends it", async () => {
  await watching();
  memory.push(new Int16Array(80_000 + 16_000).fill(7));
  memory.report(true);
  memory.finish();

  link.end();
  await settle();

  expect(types()).toEqual(["auth", "start", "chunk", "chunk", "stop"]);
  expect(socket().read().at(-1)).toEqual({ type: "stop", capture_id: CAPTURE });
  ack(0);
  ack(1);
  socket().say({ type: "ended", capture_id: CAPTURE, reason: "browser_stopped" });
  expect(socket().closed).toBe(true);
  expect(stopped).toEqual([]);
});

test("a stop made while offline is delivered after reconnecting", async () => {
  await watching();
  socket().drop();

  link.end();
  await vi.advanceTimersByTimeAsync(1000);
  await open();

  expect(types()).toEqual(["auth", "stop"]);
});

test("a session asked for but never answered is asked for again, so that it can be stopped", async () => {
  link.watch("yt:abc", memory);
  await open();
  socket().drop();

  link.end();
  await vi.advanceTimersByTimeAsync(1000);
  await open();
  socket().say({ type: "capture", stream_id: "yt:abc", capture_id: CAPTURE });
  await settle();

  expect(types()).toEqual(["auth", "start", "stop"]);
});

test("a second stream waits for the first one's stop", async () => {
  await watching();
  const next = new SoundMemory(() => Date.now());

  link.watch("twitch:x/1", next);
  await settle();

  expect(types()).toEqual(["auth", "start", "stop"]);
  socket().say({ type: "ended", capture_id: CAPTURE, reason: "browser_stopped" });
  await settle();
  expect(socket().read().at(-1)).toEqual({ type: "start", stream_id: "twitch:x/1" });
});

test.each([
  ["already_watched", { stream_id: "yt:abc" }],
  ["not_following", { stream_id: "yt:abc" }],
  ["replaced", { capture_id: CAPTURE, seq: 0 }],
  ["capture_disabled", { capture_id: CAPTURE, seq: 0 }],
])("stops for good when refused as %s", async (reason, about) => {
  await watching();

  socket().say({ type: "refused", reason, ...about });
  await vi.advanceTimersByTimeAsync(60_000);

  expect(stopped).toEqual([reason]);
  expect(socket().closed).toBe(true);
  expect(FakeSocket.all).toHaveLength(1);
});

test("stops for good when the server ends the session", async () => {
  await watching();

  socket().say({ type: "ended", capture_id: CAPTURE, reason: "kill_switch" });

  expect(stopped).toEqual(["kill_switch"]);
});

test.each([
  [4003, "disconnected"],
  [4004, "connected_again"],
])("stops for good when closed with %i", async (code, reason) => {
  await watching();

  socket().drop(code);
  await vi.advanceTimersByTimeAsync(60_000);

  expect(stopped).toEqual([reason]);
  expect(FakeSocket.all).toHaveLength(1);
});

test("stops when the browser is no longer connected to Stakeout", async () => {
  token = async () => "disconnected";

  link.watch("yt:abc", memory);
  await settle();
  socket().onopen!();
  await settle();

  expect(stopped).toEqual(["disconnected"]);
});

test.each(["before_start", "undecodable", "wrong_length", "too_large"])(
  "a chunk refused as %s isn't sent again",
  async (reason) => {
    await watching();
    await chunk(5);

    socket().say({ type: "refused", reason, capture_id: CAPTURE, seq: 0 });

    expect(memory.unanswered()).toEqual([]);
    expect(stopped).toEqual([]);
  },
);

test("starts a new session when the old one has ended", async () => {
  await watching();
  await chunk(5);

  socket().say({ type: "refused", reason: "session_ended", capture_id: CAPTURE, seq: 0 });
  await settle();

  expect(socket().read().at(-1)).toEqual({ type: "start", stream_id: "yt:abc" });
});

test("starts a new session when chunks keep landing ahead of the clock", async () => {
  await watching();
  for (const seq of [0, 1, 2]) {
    await chunk(5);
    socket().say({ type: "refused", reason: "ahead_of_clock", capture_id: CAPTURE, seq });
  }
  await settle();

  expect(types().slice(-1)).toEqual(["stop"]);
  socket().say({ type: "ended", capture_id: CAPTURE, reason: "browser_stopped" });
  await settle();
  expect(types().slice(-1)).toEqual(["start"]);
  expect(stopped).toEqual([]);
});
