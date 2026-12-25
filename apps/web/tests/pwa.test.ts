// @vitest-environment node
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { runInNewContext } from "node:vm";

import { beforeEach, expect, test, vi } from "vitest";

import manifest from "../app/manifest";

const publicFile = (path: string) =>
  readFileSync(fileURLToPath(new URL(`../public${path}`, import.meta.url)));

test("the manifest is installable: standalone from /, in the dark theme's colours", () => {
  expect(manifest()).toMatchObject({
    name: "Stakeout",
    short_name: "Stakeout",
    start_url: "/",
    display: "standalone",
    theme_color: "#0a0a0a",
    background_color: "#0a0a0a",
  });
});

test("the manifest has 192, 512 and maskable icons of the sizes it claims", () => {
  const icons = manifest().icons!;

  expect(icons.map((icon) => `${icon.sizes} ${icon.purpose ?? "any"}`)).toEqual([
    "192x192 any",
    "512x512 any",
    "512x512 maskable",
  ]);
  for (const icon of icons) {
    const png = publicFile(icon.src);
    expect(`${png.readUInt32BE(16)}x${png.readUInt32BE(20)}`).toBe(icon.sizes);
  }
});

type Listener = (event: Record<string, unknown>) => void;

let listeners: Record<string, Listener>;
let cached: Map<string, Response>;
let online: boolean;

beforeEach(() => {
  listeners = {};
  cached = new Map();
  online = true;
  const cache = {
    add: async (url: string) => void cached.set(url, new Response(`cached ${url}`)),
  };
  runInNewContext(publicFile("/sw.js").toString(), {
    self: {
      addEventListener: (type: string, listener: Listener) => (listeners[type] = listener),
      skipWaiting: vi.fn(),
      clients: { claim: vi.fn() },
    },
    caches: {
      open: async () => cache,
      match: async (url: string) => cached.get(url),
      keys: async () => [],
      delete: vi.fn(),
    },
    fetch: async () => {
      if (!online) throw new TypeError("Failed to fetch");
      return new Response("from the network");
    },
    Response,
  });
});

async function install() {
  let done: unknown;
  listeners.install({ waitUntil: (work: unknown) => (done = work) });
  await done;
}

async function request(mode: string) {
  let response: Promise<Response> | undefined;
  listeners.fetch({
    request: { mode },
    respondWith: (answer: Promise<Response>) => (response = answer),
  });
  return response && (await response).text();
}

test("the service worker keeps only the offline page", async () => {
  await install();

  expect([...cached.keys()]).toEqual(["/offline.html"]);
});

test("a page load goes to the network, and falls back to the offline page without one", async () => {
  await install();

  expect(await request("navigate")).toBe("from the network");
  online = false;
  expect(await request("navigate")).toBe("cached /offline.html");
});

test("everything that isn't a page load is left to the browser", async () => {
  await install();
  online = false;

  expect(await request("cors")).toBeUndefined();
});
