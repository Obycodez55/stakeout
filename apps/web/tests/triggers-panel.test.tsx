import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { TriggersPanel } from "../components/triggers-panel";

const api = vi.hoisted(() => ({ GET: vi.fn(), POST: vi.fn(), PATCH: vi.fn(), DELETE: vi.fn() }));
vi.mock("@/lib/browser-api", () => ({ api }));

type Item = Record<string, unknown> & { id: string; status: string };

let triggers: Item[];
let follow: Record<string, unknown>;

const trigger = (over: Partial<Item> = {}): Item => ({
  id: "t1",
  text: "tell me when they ship",
  compiled: { summary: "The release ships", keywords: ["ship", "release"] },
  kind: "one_shot",
  status: "active",
  updated_at: "2026-01-01T00:00:00Z",
  ...over,
});

const ok = (data: unknown) => ({ data, response: { ok: true, status: 200 } });
const refused = (status: number, message: string) => ({
  error: { error: { message } },
  response: { ok: false, status },
});

beforeEach(() => {
  window.location.hash = "";
  triggers = [];
  follow = { id: "f1", stream: { id: "s1" }, hype_alerts: true };
  api.GET.mockReset().mockImplementation(async (path: string) =>
    ok({ items: path === "/v1/follows" ? [{ ...follow }] : triggers.map((t) => ({ ...t })) }),
  );
  api.POST.mockReset().mockImplementation(async (_: string, { body }) => {
    const draft = trigger({ id: "t9", status: "draft", text: body.text });
    triggers.push(draft);
    return ok(draft);
  });
  api.PATCH.mockReset().mockImplementation(async (path: string, { params, body }) => {
    if (path === "/v1/follows/{stream_uuid}") return ok(Object.assign(follow, body));
    const found = triggers.find((t) => t.id === params.path.trigger_id)!;
    if (body.text) Object.assign(found, { status: "draft", updated_at: "2026-01-02T00:00:00Z" });
    return ok(Object.assign(found, body));
  });
  api.DELETE.mockReset().mockImplementation(async (_: string, { params }) => {
    triggers = triggers.filter((t) => t.id !== params.path.trigger_id);
    return { response: { ok: true, status: 204 } };
  });
});
afterEach(cleanup);

const show = (streamId = "s1") =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TriggersPanel streamId={streamId} />
    </QueryClientProvider>,
  );

const box = () => screen.findByRole("textbox", { name: "New trigger" });
const item = () => screen.findByRole("listitem");
const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const patches = () => api.PATCH.mock.calls.map(([, { body }]) => body);

async function add(text: string) {
  fireEvent.change(await box(), { target: { value: text } });
  press("Add trigger");
}

test("a new trigger shows what it was understood as, and Save activates it", async () => {
  show();

  await add("tell me when they ship");

  const draft = await item();
  expect(draft.textContent).toContain("The release ships");
  expect(draft.textContent).toContain("release");
  expect(api.POST).toHaveBeenCalledWith("/v1/streams/{stream_uuid}/triggers", {
    params: { path: { stream_uuid: "s1" } },
    body: { text: "tell me when they ship" },
  });
  expect(((await box()) as HTMLInputElement).value).toBe("");

  press("Save");

  await screen.findByRole("button", { name: "Pause" });
  expect(patches()).toEqual([{ status: "active", kind: "one_shot" }]);
});

test("the draft's kind can be changed before saving", async () => {
  triggers = [trigger({ status: "draft" })];
  show();
  await item();

  fireEvent.change(screen.getByLabelText("Alert me"), { target: { value: "repeating" } });
  press("Save");

  await waitFor(() => expect(patches()).toEqual([{ status: "active", kind: "repeating" }]));
});

test.each([
  [422, "That needs the video, which we don't watch."],
  [409, "You can have at most 10 triggers on a stream."],
  [429, "That's too many new or edited triggers on this stream."],
])("a %i refusal shows the API's message and keeps the text", async (status, message) => {
  api.POST.mockResolvedValue(refused(status, message));
  show();

  await add("when the hat is red");

  expect((await screen.findByRole("alert")).textContent).toBe(message);
  expect(((await box()) as HTMLInputElement).value).toBe("when the hat is red");
});

test("an active trigger is paused and resumed", async () => {
  triggers = [trigger()];
  show();
  await item();

  press("Pause");
  fireEvent.click(await screen.findByRole("button", { name: "Resume" }));

  await screen.findByRole("button", { name: "Pause" });
  expect(patches()).toEqual([{ status: "paused" }, { status: "active" }]);
});

test("editing the text brings the trigger back for review", async () => {
  triggers = [trigger()];
  show();
  await item();

  press("Edit");
  fireEvent.change(screen.getByRole("textbox", { name: "Trigger text" }), {
    target: { value: "tell me when they ship twice" },
  });
  press("Update");

  await screen.findByRole("button", { name: "Save" });
  expect(patches()).toEqual([{ text: "tell me when they ship twice" }]);
});

test("a refused edit says why and stays open", async () => {
  triggers = [trigger()];
  api.PATCH.mockResolvedValue(refused(422, "Not from audio."));
  show();
  await item();

  press("Edit");
  fireEvent.change(screen.getByRole("textbox", { name: "Trigger text" }), {
    target: { value: "when the hat is red" },
  });
  press("Update");

  expect((await screen.findByRole("alert")).textContent).toBe("Not from audio.");
  expect(screen.getByRole("textbox", { name: "Trigger text" })).toBeTruthy();
});

test("delete removes the trigger", async () => {
  triggers = [trigger()];
  show();
  await item();

  press("Delete");

  await waitFor(() => expect(screen.queryByRole("listitem")).toBeNull());
  expect(api.DELETE).toHaveBeenCalledWith("/v1/triggers/{trigger_id}", {
    params: { path: { trigger_id: "t1" } },
  });
});

test.each([
  ["fired", "Fired"],
  ["expired", "Stream ended"],
])("a %s trigger can only be deleted", async (status, label) => {
  triggers = [trigger({ status })];
  show();

  const row = await item();

  expect(row.textContent).toContain(label);
  expect(
    within(row)
      .getAllByRole("button")
      .map((button) => button.textContent),
  ).toEqual(["Delete"]);
});

test("the excitement chip turns hype alerts off and on", async () => {
  show();
  const chip = await screen.findByRole("button", { name: "When it gets exciting" });
  expect(chip.getAttribute("aria-pressed")).toBe("true");

  fireEvent.click(chip);

  await waitFor(() => expect(chip.getAttribute("aria-pressed")).toBe("false"));
  expect(patches()).toEqual([{ hype_alerts: false }]);
});

test.each([
  ["#new-trigger", true],
  ["", false],
])("arriving with '%s' focuses the box: %s", async (hash, focused) => {
  window.location.hash = hash;
  show();

  const input = await box();

  expect(document.activeElement === input).toBe(focused);
});

test("there are no triggers to set on a stream that isn't followed", async () => {
  show("other");
  await waitFor(() => expect(api.GET).toHaveBeenCalled());
  await new Promise((resolve) => setTimeout(resolve, 20));

  expect(screen.queryByRole("textbox")).toBeNull();
});
