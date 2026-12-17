import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { AddStream } from "../components/add-stream";

const api = vi.hoisted(() => ({ POST: vi.fn() }));
const router = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock("@/lib/browser-api", () => ({ api }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));

const preview = (over: object = {}) => ({
  stream_id: "youtube:abc",
  platform: "youtube",
  title: "Cup final",
  live: true,
  capture_enabled: true,
  stream: null,
  ...over,
});
const ok = (data: object) => ({ data, response: { status: 200 } });
const refused = (status: number, message: string) => ({
  error: { error: { message } },
  response: { status },
});

function answer({ previewed, followed }: { previewed: object; followed?: object }) {
  api.POST.mockImplementation(async (path: string) =>
    path === "/v1/streams/preview" ? previewed : followed,
  );
}

function paste(url = "https://youtu.be/abc") {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddStream />
    </QueryClientProvider>,
  );
  const box = screen.getByRole("textbox", { name: "Stream link" });
  fireEvent.change(box, { target: { value: url } });
  fireEvent.submit(box.closest("form")!);
}

const card = () => screen.findByRole("region", { name: "Stream preview" });
const followButton = () => screen.queryByRole("button", { name: "Follow" });

beforeEach(() => vi.clearAllMocks());
afterEach(cleanup);

test("a live link shows its title, platform, state and followers", async () => {
  answer({ previewed: ok(preview({ stream: { id: "s1", followers: 2, following: false } })) });

  paste();

  const text = (await card()).textContent;
  expect(text).toContain("Cup final");
  expect(text).toContain("YouTube");
  expect(text).toContain("Live");
  expect(text).toContain("2 people follow this");
  expect(api.POST).toHaveBeenCalledWith("/v1/streams/preview", {
    body: { url: "https://youtu.be/abc" },
  });
});

test("pasting a link previews it without pressing anything", async () => {
  answer({ previewed: ok(preview()) });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddStream />
    </QueryClientProvider>,
  );

  fireEvent.paste(screen.getByRole("textbox", { name: "Stream link" }), {
    clipboardData: { getData: () => " https://youtu.be/abc " },
  });

  expect((await card()).textContent).toContain("Nobody follows this yet");
  expect(api.POST).toHaveBeenCalledWith("/v1/streams/preview", {
    body: { url: "https://youtu.be/abc" },
  });
});

test("follow opens the stream page", async () => {
  answer({ previewed: ok(preview()), followed: ok({ stream: { id: "s9" } }) });
  paste();
  await card();

  fireEvent.click(followButton()!);

  await waitFor(() => expect(router.push).toHaveBeenCalledWith("/streams/s9#new-trigger"));
  expect(api.POST).toHaveBeenLastCalledWith("/v1/follows", {
    body: { url: "https://youtu.be/abc" },
  });
});

test("says it is following while the follow is on its way", async () => {
  api.POST.mockImplementation((path: string) =>
    path === "/v1/streams/preview" ? Promise.resolve(ok(preview())) : new Promise(() => {}),
  );
  paste();
  await card();

  fireEvent.click(followButton()!);

  const busy = await screen.findByRole("button", { name: "Following…" });
  expect(busy.hasAttribute("disabled")).toBe(true);
});

test("a follow that is refused says why and stays on the card", async () => {
  answer({ previewed: ok(preview()), followed: refused(409, "This stream isn't live right now.") });
  paste();
  await card();

  fireEvent.click(followButton()!);

  expect((await screen.findByRole("alert")).textContent).toBe("This stream isn't live right now.");
  expect(router.push).not.toHaveBeenCalled();
});

test("an offline link explains itself and can't be followed", async () => {
  answer({ previewed: ok(preview({ live: false, title: null })) });

  paste();

  const text = (await card()).textContent;
  expect(text).toContain("Offline");
  expect(text).toContain("isn't live right now");
  expect(followButton()).toBeNull();
});

test("a platform with capture turned off says so and can't be followed", async () => {
  answer({ previewed: ok(preview({ capture_enabled: false })) });

  paste();

  expect((await card()).textContent).toContain("Capture is turned off for YouTube");
  expect(followButton()).toBeNull();
});

test("an unsupported link shows the reason on the card", async () => {
  answer({ previewed: refused(422, "That link isn't a stream Stakeout can watch.") });

  paste("https://example.com/page");

  expect((await card()).textContent).toContain("That link isn't a stream Stakeout can watch.");
  expect(followButton()).toBeNull();
});

test("a stream already followed links to its page", async () => {
  answer({ previewed: ok(preview({ stream: { id: "s1", followers: 1, following: true } })) });

  paste();

  await card();
  expect(screen.getByRole("link", { name: "Open stream" }).getAttribute("href")).toBe(
    "/streams/s1",
  );
  expect(followButton()).toBeNull();
});

test("says so when the server can't be reached", async () => {
  api.POST.mockRejectedValue(new TypeError("Failed to fetch"));

  paste();

  expect((await card()).textContent).toContain("Can't check that link right now.");
});
