import { expect, test } from "vitest";

import { createClient } from "../src";

function recording() {
  const requests: Request[] = [];
  const fetch = async (request: Request) => {
    requests.push(request);
    return Response.json({ items: [], next_cursor: null });
  };
  return { requests, fetch };
}

test("sends the current token as a bearer token on every request", async () => {
  const { requests, fetch } = recording();
  const tokens = ["first", "second"];
  const client = createClient(async () => tokens.shift()!, {
    baseUrl: "http://api.test",
    fetch,
  });

  await client.GET("/v1/follows");
  await client.GET("/v1/follows");

  expect(requests.map((r) => r.headers.get("Authorization"))).toEqual([
    "Bearer first",
    "Bearer second",
  ]);
});

test("sends no Authorization header when there is no token", async () => {
  const { requests, fetch } = recording();
  const client = createClient(() => null, { baseUrl: "http://api.test", fetch });

  await client.GET("/v1/follows");

  expect(requests[0].headers.has("Authorization")).toBe(false);
});
