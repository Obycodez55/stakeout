import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { ConnectBrowser, SignInToConnect } from "@/components/connect-browser";

const api = vi.hoisted(() => ({ POST: vi.fn(), DELETE: vi.fn() }));
vi.mock("@/lib/browser-api", () => ({ api }));

const extension = { accepts: true, sent: [] as unknown[] };

function install() {
  vi.stubGlobal("chrome", {
    runtime: {
      sendMessage: (id: string, message: { type: string }, reply: (answer: unknown) => void) => {
        extension.sent.push([id, message]);
        reply({ ok: message.type === "ping" || extension.accepts });
      },
    },
  });
}

const show = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConnectBrowser email="ada@example.com" />
    </QueryClientProvider>,
  );

const button = () => screen.findByRole("button", { name: "Connect this browser" });

beforeEach(() => {
  extension.accepts = true;
  extension.sent = [];
  window.location.hash = "#the-nonce";
  localStorage.clear();
  api.POST.mockReset().mockResolvedValue({ data: { id: "b1", key: "the-key" } });
  api.DELETE.mockReset().mockResolvedValue({ response: { ok: true } });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("shows who is signed in and hands the extension its key and nonce", async () => {
  install();
  show();
  expect(screen.getByText("ada@example.com")).toBeTruthy();

  fireEvent.click(await button());

  expect((await screen.findByRole("status")).textContent).toContain("Connected");
  expect(extension.sent.at(-1)).toEqual([
    "mmclnfjciahmclbpplficbmippeehekm",
    { type: "connect", nonce: "the-nonce", key: "the-key" },
  ]);
  expect(api.DELETE).not.toHaveBeenCalled();
});

test("says so when the extension isn't there, and makes no browser", async () => {
  show();

  expect((await screen.findByRole("alert")).textContent).toContain("extension isn't installed");
  expect(screen.queryByRole("button")).toBeNull();
  expect(api.POST).not.toHaveBeenCalled();
});

test("says so when the page wasn't opened by the extension", async () => {
  install();
  window.location.hash = "";
  show();

  expect((await screen.findByRole("alert")).textContent).toContain("click Connect");
  expect(screen.queryByRole("button")).toBeNull();
});

test("a key the extension refuses is disconnected again", async () => {
  install();
  extension.accepts = false;
  show();

  fireEvent.click(await button());

  expect((await screen.findByRole("alert")).textContent).toContain("out of date");
  await waitFor(() =>
    expect(api.DELETE).toHaveBeenCalledWith("/v1/browsers/{browser_id}", {
      params: { path: { browser_id: "b1" } },
    }),
  );
});

test("the nonce survives signing in, which drops it from the address", async () => {
  const replace = vi.fn();
  vi.stubGlobal("location", { hash: "#the-nonce", replace });
  render(<SignInToConnect />);
  expect(replace).toHaveBeenCalledWith("/signin?next=/extension/connect");
  vi.unstubAllGlobals();
  cleanup();

  install();
  window.location.hash = "";
  show();
  fireEvent.click(await button());

  await screen.findByRole("status");
  expect(extension.sent.at(-1)).toEqual([
    expect.any(String),
    expect.objectContaining({ nonce: "the-nonce" }),
  ]);
  expect(localStorage.length).toBe(0);
});
