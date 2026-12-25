import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { PushOffer, PushSwitch } from "../components/push-settings";

const api = vi.hoisted(() => ({ GET: vi.fn(), POST: vi.fn(), DELETE: vi.fn() }));
vi.mock("@/lib/browser-api", () => ({ api }));

const ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc";
const SUBSCRIPTION = { endpoint: ENDPOINT, keys: { p256dh: "p", auth: "a" } };

let subscription: ReturnType<typeof fakeSubscription> | null;
let subscribe: ReturnType<typeof vi.fn>;
let permission: NotificationPermission;
let follows: { stream: { id: string } }[];

function fakeSubscription() {
  return {
    endpoint: ENDPOINT,
    toJSON: () => SUBSCRIPTION,
    unsubscribe: vi.fn(async () => {
      subscription = null;
      return true;
    }),
  };
}

const define = (target: object, name: string, value: unknown) =>
  Object.defineProperty(target, name, { configurable: true, value });

function device({ userAgent = "Chrome", standalone = false, push = true } = {}) {
  define(navigator, "userAgent", userAgent);
  define(window, "matchMedia", () => ({ matches: standalone }));
  if (!push) {
    delete (window as { PushManager?: unknown }).PushManager;
    return;
  }
  define(window, "PushManager", class {});
  const pushManager = { getSubscription: async () => subscription, subscribe };
  define(navigator, "serviceWorker", { ready: Promise.resolve({ pushManager }) });
  define(window, "Notification", {
    get permission() {
      return permission;
    },
    requestPermission: vi.fn(
      async () => (permission = permission === "denied" ? "denied" : "granted"),
    ),
  });
}

const show = (element: ReactElement) =>
  render(<QueryClientProvider client={new QueryClient()}>{element}</QueryClientProvider>);

const toggle = () => screen.findByRole("switch", { name: "Push on this device" });
const on = async (value: boolean) =>
  waitFor(async () => expect((await toggle()).getAttribute("aria-checked")).toBe(String(value)));

beforeEach(() => {
  subscription = null;
  permission = "default";
  follows = [{ stream: { id: "stream-1" } }];
  subscribe = vi.fn(async () => (subscription = fakeSubscription()));
  api.GET.mockReset().mockImplementation(async (path: string) =>
    path === "/v1/push/key"
      ? { data: { key: "BPub-_8" }, response: { ok: true } }
      : { data: { items: follows }, response: { ok: true } },
  );
  api.POST.mockReset().mockResolvedValue({ data: { id: "s" }, response: { ok: true } });
  api.DELETE.mockReset().mockResolvedValue({ response: { ok: true } });
  localStorage.clear();
  device();
});
afterEach(cleanup);

test("nothing is asked of the browser until the switch is used", async () => {
  show(<PushSwitch />);

  await on(false);
  expect(window.Notification.requestPermission).not.toHaveBeenCalled();
});

test("turning it on subscribes this browser and tells the API", async () => {
  show(<PushSwitch />);
  await on(false);

  fireEvent.click(await toggle());

  await on(true);
  expect(subscribe.mock.calls[0][0].userVisibleOnly).toBe(true);
  expect(api.POST).toHaveBeenCalledWith("/v1/push/subscriptions", { body: SUBSCRIPTION });
});

test("turning it off removes the subscription from the API and the browser", async () => {
  permission = "granted";
  const existing = (subscription = fakeSubscription());
  show(<PushSwitch />);
  await on(true);

  fireEvent.click(await toggle());

  await on(false);
  expect(api.DELETE).toHaveBeenCalledWith("/v1/push/subscriptions", {
    body: { endpoint: ENDPOINT },
  });
  expect(existing.unsubscribe).toHaveBeenCalledOnce();
});

test("an existing subscription is registered again, for whoever is signed in now", async () => {
  permission = "granted";
  subscription = fakeSubscription();

  show(<PushSwitch />);

  await on(true);
  await waitFor(() =>
    expect(api.POST).toHaveBeenCalledWith("/v1/push/subscriptions", { body: SUBSCRIPTION }),
  );
});

test("says why when the server can't take the subscription, and stays off", async () => {
  api.POST.mockResolvedValue({
    error: { error: { message: "Try later." } },
    response: { ok: false },
  });
  show(<PushSwitch />);
  await on(false);

  fireEvent.click(await toggle());

  expect((await screen.findByRole("alert")).textContent).toContain("Try later.");
  await on(false);
  expect(subscription).toBeNull();
});

test("says when the browser blocks notifications", async () => {
  permission = "denied";
  show(<PushSwitch />);
  await on(false);

  fireEvent.click(await toggle());

  expect((await screen.findByRole("alert")).textContent).toContain("blocked");
  expect(subscribe).not.toHaveBeenCalled();
});

test("iOS outside the installed app is told to add it to the Home Screen", async () => {
  device({ userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)", push: false });

  show(<PushSwitch />);

  expect(await screen.findByText("Add to Home Screen to get alerts here")).toBeTruthy();
  expect(screen.queryByRole("switch")).toBeNull();
});

test("a browser without push says so", async () => {
  device({ push: false });

  show(<PushSwitch />);

  expect(await screen.findByText("This browser can't receive push alerts.")).toBeTruthy();
});

test("push is offered after the first follow, and enabling it closes the offer", async () => {
  show(<PushOffer streamId="stream-1" />);

  fireEvent.click(await screen.findByRole("button", { name: "Turn on alerts" }));

  await waitFor(() => expect(screen.queryByText("Get alerts on this device?")).toBeNull());
  expect(api.POST).toHaveBeenCalledOnce();
});

test("a dismissed offer stays away", async () => {
  const first = show(<PushOffer streamId="stream-1" />);
  fireEvent.click(await screen.findByRole("button", { name: "Not now" }));
  expect(screen.queryByText("Get alerts on this device?")).toBeNull();
  first.unmount();

  show(<PushOffer streamId="stream-1" />);
  await new Promise((resolve) => setTimeout(resolve, 20));

  expect(screen.queryByText("Get alerts on this device?")).toBeNull();
});

test.each([
  ["a later follow", [{ stream: { id: "stream-1" } }, { stream: { id: "stream-2" } }]],
  ["a stream that isn't followed", [{ stream: { id: "stream-2" } }]],
])("no offer for %s", async (_, list) => {
  follows = list;

  show(<PushOffer streamId="stream-1" />);
  await new Promise((resolve) => setTimeout(resolve, 20));

  expect(screen.queryByText("Get alerts on this device?")).toBeNull();
});
