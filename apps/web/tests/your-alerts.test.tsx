import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { YourAlerts } from "@/components/your-alerts";

const api = vi.hoisted(() => ({ GET: vi.fn() }));
vi.mock("@/lib/browser-api", () => ({ api }));

const alert = (id: string, fields: object = {}) => ({
  id,
  title: `Alert ${id}`,
  quote: `said ${id}`,
  stream_time: 3733.4,
  deep_link: `https://youtu.be/${id}`,
  quiet: false,
  ...fields,
});

const page = (...items: object[]) => ({ items, next_cursor: null });

const show = (initial?: ReturnType<typeof page>) =>
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <YourAlerts streamId="s1" broadcastStartedAt={null} initial={initial as never} />
    </QueryClientProvider>,
  );

const titles = () => screen.queryAllByRole("heading", { level: 3 }).map((h) => h.textContent);

beforeEach(() => {
  vi.useFakeTimers();
  api.GET.mockReset();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

test("lists each alert's headline, quote, time and link, and marks the quiet ones", () => {
  show(
    page(
      alert("2", { quiet: true, context: "The price is out" }),
      alert("1", { quote: null, deep_link: null }),
    ),
  );

  expect(screen.getByRole("region", { name: "Your alerts" })).toBeTruthy();
  const [quiet, loud] = screen.getAllByRole("listitem");
  expect(quiet.textContent).toContain("Alert 2");
  expect(quiet.textContent).toContain("The price is out");
  expect(quiet.textContent).toContain("said 2");
  expect(quiet.textContent).toContain("1:02:13");
  expect(quiet.textContent).toContain("sent quietly");
  expect(screen.getByRole("link").getAttribute("href")).toBe("https://youtu.be/2");
  expect(loud.textContent).toContain("Alert 1");
  expect(loud.textContent).not.toContain("sent quietly");
});

test("reads the newest twenty again every 30 seconds", async () => {
  api.GET.mockResolvedValue({ data: page(alert("2"), alert("1")), response: { status: 200 } });
  show(page(alert("1")));
  expect(api.GET).not.toHaveBeenCalled();

  await act(() => vi.advanceTimersByTimeAsync(30_001));

  expect(api.GET).toHaveBeenCalledWith("/v1/alerts", {
    params: { query: { stream_id: "s1", limit: 20 } },
  });
  expect(titles()).toEqual(["Alert 2", "Alert 1"]);
});

test("says when there are none", () => {
  show(page());

  expect(screen.getByText("No alerts yet.")).toBeTruthy();
});

test("says when they can't be loaded", async () => {
  api.GET.mockResolvedValue({ response: { status: 500 } });
  show();

  await act(() => vi.advanceTimersByTimeAsync(0));

  expect(screen.getByText("Can't load your alerts.")).toBeTruthy();
});

test("keeps what it has when a refresh fails", async () => {
  api.GET.mockResolvedValue({ response: { status: 500 } });
  show(page(alert("1")));

  await act(() => vi.advanceTimersByTimeAsync(30_001));

  expect(api.GET).toHaveBeenCalled();
  expect(titles()).toEqual(["Alert 1"]);
  expect(screen.queryByText("Can't load your alerts.")).toBeNull();
});
