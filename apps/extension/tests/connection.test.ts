import { beforeEach, expect, test, vi } from "vitest";
import { browser } from "wxt/browser";
import { fakeBrowser } from "wxt/testing/fake-browser";

import {
  browserToken,
  followStream,
  handleWebMessage,
  loadState,
  startConnect,
} from "../lib/connection";

const WEB = "http://localhost:3000";
const API = "http://localhost:8000";

const requests: Request[] = [];
let answer: (request: Request) => Response | Promise<Response>;

const json = (body: unknown, status = 200) => Response.json(body, { status });

const connected = (request: Request) =>
  request.url === `${API}/v1/browsers/token`
    ? json({ token: "a-token", expires_at: "2027-01-01T00:10:00Z" })
    : json({ id: "u", email: "ada@example.com", telegram_connected: false });

beforeEach(() => {
  fakeBrowser.reset();
  requests.length = 0;
  answer = connected;
  vi.stubGlobal("fetch", async (input: Request | string, init?: RequestInit) => {
    const request = new Request(input, init);
    requests.push(request.clone());
    return answer(request);
  });
});

/** Presses Connect in the popup and returns the nonce it put in the page's address. */
async function connect(): Promise<string> {
  const create = vi.spyOn(browser.tabs, "create").mockResolvedValue({} as never);
  await startConnect();
  const url = new URL(create.mock.lastCall![0].url!);
  expect(url.origin + url.pathname).toBe(`${WEB}/extension/connect`);
  return url.hash.slice(1);
}

const hand = (nonce: string, key = "the-key", origin: string | undefined = WEB) =>
  handleWebMessage({ type: "connect", nonce, key }, origin);

test("takes the key the web app sends with its nonce, and shows the user's email", async () => {
  const nonce = await connect();

  expect(nonce).toMatch(/^[\w-]{43}$/);
  expect(await hand(nonce)).toEqual({ ok: true });
  expect(await loadState()).toEqual({ status: "connected", email: "ada@example.com" });
  expect(await requests[0]!.json()).toEqual({ key: "the-key" });
  expect(requests[0]!.url).not.toContain("the-key");
  expect(requests[1]!.headers.get("Authorization")).toBe("Bearer a-token");
});

test.each([
  ["another site", "https://evil.example"],
  ["another port on the same host", "http://localhost:3001"],
  ["a sender with no origin", undefined],
])("refuses a key from %s", async (_, origin) => {
  const nonce = await connect();

  expect(await handleWebMessage({ type: "connect", nonce, key: "the-key" }, origin)).toEqual({
    ok: false,
  });
  expect(await loadState()).toEqual({ status: "disconnected" });
  expect(await hand(nonce)).toEqual({ ok: true });
});

test("refuses a key with a nonce it didn't make", async () => {
  expect(await hand("made-up")).toEqual({ ok: false });

  await connect();

  expect(await hand("made-up")).toEqual({ ok: false });
  expect(await loadState()).toEqual({ status: "disconnected" });
});

test("accepts a nonce once, however fast it is sent again", async () => {
  const nonce = await connect();

  const answers = await Promise.all([hand(nonce, "first"), hand(nonce, "second")]);
  await loadState();

  expect(answers).toEqual([{ ok: true }, { ok: false }]);
  expect(await requests[0]!.json()).toEqual({ key: "first" });
});

test("only the newest connect attempt is accepted", async () => {
  const old = await connect();
  const newest = await connect();

  expect(await hand(old)).toEqual({ ok: false });
  expect(await hand(newest)).toEqual({ ok: true });
});

test("answers the web app's check that it is installed, and no one else's", async () => {
  expect(await handleWebMessage({ type: "ping" }, WEB)).toEqual({ ok: true });
  expect(await handleWebMessage({ type: "ping" }, "https://evil.example")).toEqual({ ok: false });
});

test.each([null, "connect", { type: "connect" }, { type: "something else" }])(
  "ignores the message %j",
  async (message) => {
    await connect();

    expect(await handleWebMessage(message, WEB)).toEqual({ ok: false });
  },
);

test("without a key it asks the API nothing", async () => {
  expect(await loadState()).toEqual({ status: "disconnected" });
  expect(requests).toEqual([]);
});

test("a refused key means disconnected, and the key is dropped", async () => {
  await hand(await connect());
  await loadState();
  answer = () => json({ error: { code: "UNAUTHENTICATED" } }, 401);

  expect(await loadState()).toEqual({ status: "disconnected" });

  requests.length = 0;
  expect(await loadState()).toEqual({ status: "disconnected" });
  expect(requests).toEqual([]);
});

test.each([
  [
    "the network is down",
    () => {
      throw new TypeError("Failed to fetch");
    },
  ],
  ["the API is failing", () => json({}, 500)],
])("when %s it stays connected", async (_, failure) => {
  await hand(await connect());
  await loadState();
  answer = failure;

  expect(await loadState()).toEqual({ status: "unreachable", email: "ada@example.com" });

  answer = connected;
  expect(await loadState()).toEqual({ status: "connected", email: "ada@example.com" });
});

test("a refusal of an old key doesn't drop a new one", async () => {
  await hand(await connect(), "old");
  const nonce = await connect();
  answer = async () => {
    await hand(nonce, "new");
    return json({}, 401);
  };

  await loadState();
  answer = connected;
  requests.length = 0;
  await loadState();

  expect(await requests[0]!.json()).toEqual({ key: "new" });
});

const STREAM = "https://www.twitch.tv/lofigirl";

test("follows a stream as a browser that can capture it", async () => {
  await hand(await connect());
  const followed = { stream: { stream_id: "twitch:lofigirl/1" } };
  answer = (request) =>
    request.url === `${API}/v1/follows` ? json(followed, 201) : connected(request);

  expect(await followStream(STREAM)).toEqual({ url: STREAM, streamId: "twitch:lofigirl/1" });
  expect(await requests[1]!.json()).toEqual({ url: STREAM, capture: "browser" });
  expect(requests[1]!.headers.get("Authorization")).toBe("Bearer a-token");
});

test("a refused follow gives the API's reason", async () => {
  await hand(await connect());
  const message = "Stakeout can't check this stream right now.";
  answer = (request) =>
    request.url === `${API}/v1/follows`
      ? json({ error: { code: "STREAM_UNCHECKABLE", message } }, 503)
      : connected(request);

  expect(await followStream(STREAM)).toEqual({ url: STREAM, refused: message });
});

test.each([
  [
    "the network is down",
    () => {
      throw new TypeError("Failed to fetch");
    },
  ],
  ["the API answers with nothing readable", () => new Response("", { status: 502 })],
])("when %s a follow says so", async (_, failure) => {
  await hand(await connect());
  answer = failure;

  expect(await followStream(STREAM)).toEqual({
    url: STREAM,
    refused: "Can't reach Stakeout right now.",
  });
});

test("hands out a fresh token with the time it expires", async () => {
  await hand(await connect());

  expect(await browserToken()).toEqual({
    token: "a-token",
    expiresAt: Date.parse("2027-01-01T00:10:00Z"),
  });
});

test("a browser that isn't connected has no token", async () => {
  expect(await browserToken()).toBe("disconnected");
});

test("a disconnected browser can't follow", async () => {
  expect(await followStream(STREAM)).toEqual({
    url: STREAM,
    refused: "This browser isn't connected to Stakeout.",
  });
  expect(requests).toEqual([]);
});
