import { browser } from "wxt/browser";

import {
  followStream,
  loadState,
  startConnect,
  type ConnectionState,
  type FollowResult,
} from "../../lib/connection";
import { popupView } from "../../lib/popup";
import type { TabState } from "../../lib/sites";

const status = document.querySelector<HTMLParagraphElement>("#status")!;
const connect = document.querySelector<HTMLButtonElement>("#connect")!;
const section = document.querySelector<HTMLElement>("#tab")!;
const stream = document.querySelector<HTMLParagraphElement>("#stream")!;
const message = document.querySelector<HTMLParagraphElement>("#message")!;
const watch = document.querySelector<HTMLButtonElement>("#watch")!;

let tab: TabState | null = null;
let followed: FollowResult | undefined;

function describe(state: ConnectionState): string {
  if (state.status === "disconnected") return "This browser isn't connected to Stakeout.";
  const who = state.email ? `Connected as ${state.email}` : "Connected";
  return state.status === "connected" ? who : `${who}. Can't reach Stakeout right now.`;
}

function render(): void {
  const view = popupView(tab, followed);
  stream.textContent = view.stream;
  // Rewriting the same text would have a screen reader announce it again.
  if (message.textContent !== view.message) message.textContent = view.message;
  watch.hidden = !view.watch;
}

async function readTab(): Promise<void> {
  const [active] = await browser.tabs.query({ active: true, currentWindow: true });
  try {
    tab = await browser.tabs.sendMessage(active!.id!, { type: "stakeout:tab" });
  } catch {
    tab = null;
  }
  render();
}

async function follow(): Promise<void> {
  if (!tab || !("stream" in tab) || !tab.stream) return;
  watch.disabled = true;
  followed = await followStream(tab.stream.url);
  watch.disabled = false;
  render();
}

connect.addEventListener("click", () => void startConnect());
watch.addEventListener("click", () => void follow());

void loadState().then(async (state) => {
  status.textContent = describe(state);
  connect.hidden = state.status !== "disconnected";
  if (state.status === "disconnected") return;
  await readTab();
  section.hidden = false;
  setInterval(() => void readTab(), 1000);
});
