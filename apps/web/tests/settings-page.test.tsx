import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import Settings from "../app/(app)/settings/page";

const server = vi.hoisted(() => ({ userId: "user-1" as string | null, connected: false }));
const api = vi.hoisted(() => ({ GET: vi.fn(), POST: vi.fn(), DELETE: vi.fn() }));

vi.mock("@/auth", () => ({
  auth: async () => server.userId && { user: { id: server.userId } },
  signOut: vi.fn(),
}));
vi.mock("@/lib/server-api", () => ({
  serverApi: () => ({
    GET: async () => ({
      data: { email: "ada@example.com", telegram_connected: server.connected },
    }),
  }),
}));
vi.mock("@/lib/browser-api", () => ({ api }));
vi.mock("next/navigation", () => ({
  redirect: (to: string) => {
    throw new Error(`redirect ${to}`);
  },
}));

const show = async () =>
  render(<QueryClientProvider client={new QueryClient()}>{await Settings()}</QueryClientProvider>);

const tab = { opener: {} as unknown, location: { href: "" }, close: vi.fn() };

beforeEach(() => {
  server.userId = "user-1";
  server.connected = false;
  tab.location.href = "";
  vi.stubGlobal(
    "open",
    vi.fn(() => tab),
  );
  api.GET.mockReset().mockImplementation(async () => ({
    data: { email: "ada@example.com", telegram_connected: server.connected },
    response: { ok: true },
  }));
  api.POST.mockReset().mockResolvedValue({
    data: { url: "https://t.me/stakeout_bot?start=code" },
    response: { ok: true },
  });
  api.DELETE.mockReset().mockImplementation(async () => {
    server.connected = false;
    return { response: { ok: true } };
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("shows the email, push on this device, Telegram and sign out", async () => {
  await show();

  expect(screen.getByText("ada@example.com")).toBeTruthy();
  // jsdom has no push, which the switch says in its place.
  expect(await screen.findByText("This browser can't receive push alerts.")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Connect Telegram" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
});

test("connecting opens the bot's link from one tap", async () => {
  await show();

  fireEvent.click(screen.getByRole("button", { name: "Connect Telegram" }));

  // Opened in the tap itself, or the browser would block it.
  expect(window.open).toHaveBeenCalledOnce();
  await waitFor(() => expect(tab.location.href).toBe("https://t.me/stakeout_bot?start=code"));
  expect(tab.opener).toBeNull();
  expect(api.POST).toHaveBeenCalledWith("/v1/telegram/link");
});

test("a link that can't be made closes the new tab and says why", async () => {
  api.POST.mockResolvedValue({
    error: { error: { message: "Telegram isn't set up on this server." } },
    response: { ok: false },
  });
  await show();

  fireEvent.click(screen.getByRole("button", { name: "Connect Telegram" }));

  expect((await screen.findByRole("alert")).textContent).toContain("isn't set up");
  expect(tab.close).toHaveBeenCalledOnce();
});

test("a connected account can be disconnected", async () => {
  server.connected = true;
  await show();

  fireEvent.click(screen.getByRole("button", { name: "Disconnect Telegram" }));

  expect(await screen.findByRole("button", { name: "Connect Telegram" })).toBeTruthy();
  expect(api.DELETE).toHaveBeenCalledWith("/v1/telegram");
});

test("signed out, it sends you to sign in", async () => {
  server.userId = null;

  await expect(Settings()).rejects.toThrow("redirect /signin");
});
