import { expect, test, vi } from "vitest";

import { createTokenStore } from "../lib/token-store";

const MINUTE = 60_000;

function setup(options: { signedIn?: () => boolean; apiStatus?: (token: string) => number } = {}) {
  let now = Date.parse("2026-01-01T00:00:00Z");
  let issued = 0;
  const signedOut = vi.fn();
  const sent: { token: string | null; body: string }[] = [];

  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/token") {
      if (options.signedIn && !options.signedIn()) return new Response(null, { status: 401 });
      issued += 1;
      const expires_at = new Date(now + 10 * MINUTE).toISOString();
      return Response.json({ token: `token-${issued}`, expires_at });
    }
    const request = input as Request;
    const token = request.headers.get("Authorization")?.replace("Bearer ", "") ?? null;
    sent.push({ token, body: await request.text() });
    return new Response(null, { status: options.apiStatus?.(token!) ?? 200 });
  });

  const store = createTokenStore({ fetch, now: () => now, onSignedOut: signedOut });
  const call = async (body?: string) => {
    const token = await store.getToken();
    return store.fetch(
      new Request("http://api.test/v1/me", {
        method: body ? "POST" : "GET",
        headers: { Authorization: `Bearer ${token}` },
        body,
      }),
    );
  };
  const advance = (ms: number) => (now += ms);
  return { store, call, advance, sent, signedOut, issued: () => issued };
}

test("keeps the token until a minute before it expires, then fetches a new one", async () => {
  const { store, advance } = setup();

  expect(await store.getToken()).toBe("token-1");
  advance(9 * MINUTE - 1000);
  expect(await store.getToken()).toBe("token-1");
  advance(1000);
  expect(await store.getToken()).toBe("token-2");
});

test("concurrent callers share one refresh", async () => {
  const { store, issued } = setup();

  const tokens = await Promise.all([store.getToken(), store.getToken(), store.getToken()]);

  expect(tokens).toEqual(["token-1", "token-1", "token-1"]);
  expect(issued()).toBe(1);
});

test("a 401 from the API refreshes once and retries with the same body", async () => {
  const { call, sent } = setup({ apiStatus: (token) => (token === "token-1" ? 401 : 200) });

  const response = await call("hello");

  expect(response.status).toBe(200);
  expect(sent).toEqual([
    { token: "token-1", body: "hello" },
    { token: "token-2", body: "hello" },
  ]);
});

test("a second 401 is returned to the caller", async () => {
  const { call, sent, signedOut } = setup({ apiStatus: () => 401 });

  const response = await call();

  expect(response.status).toBe(401);
  expect(sent).toHaveLength(2);
  expect(signedOut).not.toHaveBeenCalled();
});

test("requests failing together refresh only once", async () => {
  const { call, issued } = setup({ apiStatus: (token) => (token === "token-1" ? 401 : 200) });

  const responses = await Promise.all([call(), call()]);

  expect(responses.map((r) => r.status)).toEqual([200, 200]);
  expect(issued()).toBe(2);
});

test("a refused refresh reports the user signed out", async () => {
  let signedIn = true;
  const { store, call, signedOut } = setup({ signedIn: () => signedIn, apiStatus: () => 401 });
  await store.getToken();
  signedIn = false;

  const response = await call();

  expect(response.status).toBe(401);
  expect(signedOut).toHaveBeenCalled();
});

test("a token endpoint that fails is not a sign-out", async () => {
  const signedOut = vi.fn();
  const store = createTokenStore({
    fetch: async () => new Response(null, { status: 500 }),
    onSignedOut: signedOut,
  });

  await expect(store.getToken()).rejects.toThrow();
  expect(signedOut).not.toHaveBeenCalled();
});
