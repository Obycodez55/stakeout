import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";

import { StreamSettings } from "../components/stream-settings";

const api = vi.hoisted(() => ({ GET: vi.fn(), PATCH: vi.fn() }));
vi.mock("@/lib/browser-api", () => ({ api }));

let follow: Record<string, unknown>;
let telegram: boolean;

beforeAll(() => {
  // jsdom has the element but not its modal methods.
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
});

beforeEach(() => {
  follow = {
    id: "follow-1",
    stream: { id: "stream-1" },
    auto_alerts: null,
    hype_alerts: true,
    push: true,
    telegram: true,
  };
  telegram = true;
  api.GET.mockReset().mockImplementation(async (path: string) => ({
    data: path === "/v1/me" ? { telegram_connected: telegram } : { items: [{ ...follow }] },
    response: { ok: true },
  }));
  api.PATCH.mockReset().mockImplementation(async (_: string, { body }) => {
    Object.assign(follow, body);
    return { data: follow, response: { ok: true } };
  });
});
afterEach(cleanup);

async function open(streamId = "stream-1") {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <StreamSettings streamId={streamId} />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Alert settings" }));
}

const box = (name: string) => screen.getByRole("switch", { name }) as HTMLButtonElement;
const patched = () => api.PATCH.mock.calls.map(([, { params, body }]) => [params.path, body]);

test.each([
  ["Hype alerts", "hype_alerts"],
  ["Push", "push"],
  ["Telegram", "telegram"],
])("turning %s off changes only that setting of this stream", async (name, field) => {
  await open();
  await waitFor(() => expect(box(name).disabled).toBe(false));

  fireEvent.click(box(name));

  await waitFor(() => expect(box(name).getAttribute("aria-checked")).toBe("false"));
  expect(patched()).toEqual([[{ stream_uuid: "stream-1" }, { [field]: false }]]);
});

test.each([
  ["on", true],
  ["off", false],
  ["no-triggers", null],
])("automatic alerts can be set to %s", async (value, sent) => {
  follow.auto_alerts = sent === null ? true : null;
  await open();

  fireEvent.change(screen.getByLabelText("Automatic alerts"), { target: { value } });

  await waitFor(() =>
    expect(patched()).toEqual([[{ stream_uuid: "stream-1" }, { auto_alerts: sent }]]),
  );
});

test("a change that fails is put back and said", async () => {
  api.PATCH.mockResolvedValue({
    error: { error: { message: "Try later." } },
    response: { ok: false },
  });
  await open();

  fireEvent.click(box("Push"));

  expect((await screen.findByRole("alert")).textContent).toContain("Try later.");
  expect(box("Push").getAttribute("aria-checked")).toBe("true");
});

test("Telegram is disabled, with a link to connect it, while the account has none", async () => {
  telegram = false;
  await open();

  expect(await screen.findByRole("link", { name: "Connect Telegram" })).toHaveProperty(
    "pathname",
    "/settings",
  );
  expect(box("Telegram").disabled).toBe(true);
  expect(box("Telegram").getAttribute("aria-checked")).toBe("false");
});

test("there's nothing to set for a stream that isn't followed", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <StreamSettings streamId="other" />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(api.GET).toHaveBeenCalled());
  await new Promise((resolve) => setTimeout(resolve, 20));

  expect(screen.queryByRole("button", { name: "Alert settings" })).toBeNull();
});
