import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import Home from "../app/(app)/page";

const server = vi.hoisted(() => ({
  userId: null as string | null,
  follows: undefined as unknown[] | undefined,
}));

vi.mock("@/auth", () => ({
  auth: async () => server.userId && { user: { id: server.userId } },
}));
vi.mock("@/lib/server-api", () => ({
  serverApi: () => ({
    GET: async () => ({ data: server.follows && { items: server.follows } }),
  }),
}));
// Never settles, so what's shown is what the server rendered.
vi.mock("@/lib/browser-api", () => ({ api: { GET: () => new Promise(() => {}) } }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: () => {} }) }));

const follow = (title: string | null, status: string, url = "https://example.com/a.m3u8") => ({
  id: `${title ?? url}-follow`,
  stream: { id: `${title ?? url}-stream`, platform: "youtube", url, title, status },
});

const show = (page: ReactElement) =>
  render(<QueryClientProvider client={new QueryClient()}>{page}</QueryClientProvider>);

beforeEach(() => {
  server.userId = null;
  server.follows = [];
});
afterEach(cleanup);

test("the signed-out home page says what Stakeout does and offers sign-in", async () => {
  show(await Home());

  expect(screen.getByRole("heading", { level: 1 }).textContent).toContain("live streams");
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/signin");
  expect(screen.queryByRole("list", { name: "Followed streams" })).toBeNull();
});

test("lists followed streams with live or ended status, live ones first", async () => {
  server.userId = "user-1";
  server.follows = [
    follow("Old final", "ended"),
    follow("Cup match", "live"),
    follow("Broken feed", "error"),
    follow("Paused one", "capture_disabled"),
  ];

  show(await Home());

  const items = within(screen.getByRole("list", { name: "Followed streams" })).getAllByRole(
    "listitem",
  );
  expect(items.map((item) => item.textContent)).toEqual([
    expect.stringMatching(/Cup match.*Live/),
    expect.stringMatching(/Old final.*Ended/),
    expect.stringMatching(/Broken feed.*Capture failed/),
    expect.stringMatching(/Paused one.*Not capturing/),
  ]);
});

test("links each followed stream to its page, under a box to add more", async () => {
  server.userId = "user-1";
  server.follows = [follow("Cup match", "live")];

  show(await Home());

  expect(screen.getByRole("link", { name: /Cup match/ }).getAttribute("href")).toBe(
    "/streams/Cup match-stream",
  );
  expect(screen.getByRole("textbox", { name: "Stream link" })).toBeTruthy();
});

test("names a stream without a title by its link", async () => {
  server.userId = "user-1";
  server.follows = [follow(null, "live", "https://example.com/camera.m3u8")];

  show(await Home());

  expect(screen.getByRole("listitem").textContent).toContain("https://example.com/camera.m3u8");
});

test("says so when nothing is followed yet", async () => {
  server.userId = "user-1";

  show(await Home());

  expect(screen.getByText("You don't follow any streams yet.")).toBeTruthy();
});

test("says so when the streams can't be loaded", async () => {
  server.userId = "user-1";
  server.follows = undefined;

  show(await Home());

  expect(screen.getByText("Can't load your streams.")).toBeTruthy();
});
