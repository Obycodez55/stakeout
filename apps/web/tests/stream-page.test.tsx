import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import StreamPage from "../app/(app)/streams/[id]/page";

const server = vi.hoisted(() => ({
  userId: "user-1" as string | null,
  status: 200,
  stream: {} as Record<string, unknown>,
  follows: [] as unknown[],
  triggers: [] as unknown[],
  alerts: [] as unknown[],
}));
const api = vi.hoisted(() => ({ GET: vi.fn(), POST: vi.fn(), DELETE: vi.fn() }));
const live = vi.hoisted(() => ({ onStatus: () => {} }));
const refresh = vi.hoisted(() => vi.fn());
const push = vi.hoisted(() => vi.fn());

vi.mock("@/lib/use-stream-events", () => ({
  useStreamEvents: (_: string, handlers: typeof live) => Object.assign(live, handlers),
}));

vi.mock("@/components/hype-graph", () => ({ HypeGraph: () => null }));
vi.mock("@/auth", () => ({
  auth: async () => server.userId && { user: { id: server.userId } },
}));
vi.mock("@/lib/server-api", () => ({
  serverApi: () => ({
    GET: async (path: string) =>
      path === "/v1/follows"
        ? { data: { items: server.follows }, response: { status: 200 } }
        : path === "/v1/alerts"
          ? { data: { items: server.alerts, next_cursor: null }, response: { status: 200 } }
          : path.endsWith("/timeline") || path.endsWith("/hype")
            ? { data: { items: [], next_cursor: null }, response: { status: 200 } }
            : {
                data: server.status === 200 ? server.stream : undefined,
                response: { status: server.status },
              },
  }),
}));
vi.mock("@/lib/browser-api", () => ({ api }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh, push }),
  notFound: () => {
    throw new Error("NOT_FOUND");
  },
  redirect: (to: string) => {
    throw new Error(`REDIRECT ${to}`);
  },
}));

const open = async () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      {await StreamPage({
        params: Promise.resolve({ id: "s1" }),
        searchParams: Promise.resolve({}),
      })}
    </QueryClientProvider>,
  );

beforeEach(() => {
  vi.clearAllMocks();
  server.userId = "user-1";
  server.status = 200;
  server.stream = {
    id: "s1",
    platform: "twitch",
    url: "https://twitch.tv/ada",
    title: "Ada builds a compiler",
    status: "live",
  };
  server.follows = [];
  server.triggers = [];
  server.alerts = [];
  api.GET.mockImplementation(async (path: string) => ({
    data:
      path === "/v1/follows"
        ? { items: server.follows }
        : path.endsWith("/triggers")
          ? { items: server.triggers }
          : { telegram_connected: false },
    response: { ok: true, status: 200 },
  }));
});
afterEach(cleanup);

test("the header shows title, platform and status", async () => {
  await open();

  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Ada builds a compiler");
  expect(screen.getByRole("region", { name: "Stream" }).textContent).toMatch(/Twitch.*Live/);
  expect(screen.getByRole("button", { name: "Follow" })).toBeTruthy();
});

test("unfollows a followed stream, then follows it again", async () => {
  server.follows = [{ id: "f1", stream: { id: "s1" } }];
  api.DELETE.mockResolvedValue({ response: { ok: true, status: 204 } });
  api.POST.mockResolvedValue({
    data: { stream: { id: "s1" } },
    response: { ok: true, status: 201 },
  });
  await open();

  const header = within(screen.getByRole("region", { name: "Stream" }));
  fireEvent.click(header.getByRole("button", { name: "Unfollow" }));
  fireEvent.click(await header.findByRole("button", { name: "Follow" }));

  expect(await screen.findByRole("button", { name: "Unfollow" })).toBeTruthy();
  expect(api.DELETE).toHaveBeenCalledWith("/v1/follows/{stream_uuid}", {
    params: { path: { stream_uuid: "s1" } },
  });
  expect(api.POST).toHaveBeenCalledWith("/v1/follows", {
    body: { url: "https://twitch.tv/ada" },
  });
});

test("following from an old broadcast's page goes to the one now being followed", async () => {
  api.POST.mockResolvedValue({
    data: { stream: { id: "s2" } },
    response: { ok: true, status: 201 },
  });
  await open();

  fireEvent.click(screen.getByRole("button", { name: "Follow" }));

  await vi.waitFor(() => expect(push).toHaveBeenCalledWith("/streams/s2"));
  expect(screen.getByRole("button", { name: "Follow" })).toBeTruthy();
});

test("asks before unfollowing when there are triggers to lose", async () => {
  server.follows = [{ id: "f1", stream: { id: "s1" } }];
  server.triggers = [
    { id: "t1", text: "goals", compiled: {}, status: "active" },
    { id: "t2", text: "red cards", compiled: {}, status: "paused" },
  ];
  api.DELETE.mockResolvedValue({ response: { ok: true, status: 204 } });
  await open();
  const header = within(screen.getByRole("region", { name: "Stream" }));

  fireEvent.click(header.getByRole("button", { name: "Unfollow" }));
  expect((await header.findByRole("group")).textContent).toContain("deletes your 2 triggers");
  fireEvent.click(header.getByRole("button", { name: "Keep following" }));
  expect(api.DELETE).not.toHaveBeenCalled();

  fireEvent.click(header.getByRole("button", { name: "Unfollow" }));
  fireEvent.click(await header.findByRole("button", { name: "Unfollow and delete" }));

  expect(await header.findByRole("button", { name: "Follow" })).toBeTruthy();
  expect(api.DELETE).toHaveBeenCalledTimes(1);
});

test("doesn't unfollow when it can't tell whether there are triggers", async () => {
  server.follows = [{ id: "f1", stream: { id: "s1" } }];
  api.GET.mockImplementation(async () => ({ response: { ok: false, status: 500 } }));
  await open();

  fireEvent.click(screen.getByRole("button", { name: "Unfollow" }));

  expect((await screen.findByRole("alert")).textContent).toContain("Couldn't unfollow");
  expect(api.DELETE).not.toHaveBeenCalled();
});

test("a refused follow says why", async () => {
  api.POST.mockResolvedValue({
    error: { error: { message: "This stream isn't live right now." } },
    response: { ok: false, status: 409 },
  });
  await open();

  fireEvent.click(screen.getByRole("button", { name: "Follow" }));

  expect((await screen.findByRole("alert")).textContent).toBe("This stream isn't live right now.");
});

test("shows the timeline, and alert settings for a followed stream", async () => {
  server.follows = [{ id: "f1", stream: { id: "s1" } }];

  await open();

  expect(screen.getByRole("region", { name: "Timeline" })).toBeTruthy();
  expect(await screen.findByRole("button", { name: "Alert settings" })).toBeTruthy();
});

test("reads the header again when the stream's status changes", async () => {
  await open();

  live.onStatus();

  expect(refresh).toHaveBeenCalled();
});

test("a stream that doesn't exist is not found", async () => {
  server.status = 404;

  await expect(open()).rejects.toThrow("NOT_FOUND");
});

test("asks a signed-out visitor to sign in", async () => {
  server.userId = null;

  await expect(open()).rejects.toThrow("REDIRECT /signin");
});

test("a followed stream's settings and triggers don't wait for the browser to read follows", async () => {
  server.follows = [
    { id: "f1", stream: { id: "s1" }, auto_alerts: null, hype_alerts: true, push: true },
  ];
  api.GET.mockImplementation(() => new Promise(() => {}));

  await open();

  expect(screen.getByRole("heading", { name: "Triggers" })).toBeTruthy();
});

test("the server's first render already has your alerts", async () => {
  server.alerts = [
    { id: "a1", title: "The price is out", quote: null, stream_time: 5, quiet: true },
  ];
  api.GET.mockImplementation(() => new Promise(() => {}));

  await open();

  const alerts = screen.getByRole("region", { name: "Your alerts" });
  expect(alerts.textContent).toMatch(/sent quietlyThe price is out/);
});
