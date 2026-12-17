import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { signOutHere } from "../lib/push";

const api = vi.hoisted(() => ({ GET: vi.fn(), POST: vi.fn(), DELETE: vi.fn() }));
vi.mock("@/lib/browser-api", () => ({ api }));

const ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc";
const unsubscribe = vi.fn(async () => true);
const signOut = vi.fn(async () => {});

const define = (target: object, name: string, value: unknown) =>
  Object.defineProperty(target, name, { configurable: true, value });

function device(subscription: object | null) {
  define(window, "PushManager", class {});
  define(window, "Notification", { permission: "granted" });
  define(navigator, "serviceWorker", {
    getRegistration: async () => ({
      pushManager: { getSubscription: async () => subscription },
    }),
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  api.DELETE.mockResolvedValue({ response: { ok: true } });
});
afterEach(() => {
  delete (window as { PushManager?: unknown }).PushManager;
});

test("turns push off on this device before signing out", async () => {
  device({ endpoint: ENDPOINT, unsubscribe });

  await signOutHere(signOut);

  expect(api.DELETE).toHaveBeenCalledWith("/v1/push/subscriptions", {
    body: { endpoint: ENDPOINT },
  });
  expect(unsubscribe.mock.invocationCallOrder[0]).toBeLessThan(signOut.mock.invocationCallOrder[0]);
});

test("signs out even when the server can't be told", async () => {
  device({ endpoint: ENDPOINT, unsubscribe });
  api.DELETE.mockRejectedValue(new Error("offline"));

  await signOutHere(signOut);

  expect(unsubscribe).toHaveBeenCalled();
  expect(signOut).toHaveBeenCalled();
});

test("signs out where there is no push", async () => {
  await signOutHere(signOut);

  expect(signOut).toHaveBeenCalled();
  expect(api.DELETE).not.toHaveBeenCalled();
});
