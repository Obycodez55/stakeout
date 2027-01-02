import { browser } from "wxt/browser";

import { stored } from "../../lib/capture";
import {
  loadState,
  startConnect,
  type ConnectionState,
  type FollowResult,
} from "../../lib/connection";
import type { Message } from "../../lib/messages";
import { popupView } from "../../lib/popup";
import type { TabState } from "../../lib/sites";

const status = document.querySelector<HTMLParagraphElement>("#status")!;
const connect = document.querySelector<HTMLButtonElement>("#connect")!;
const section = document.querySelector<HTMLElement>("#tab")!;
const stream = document.querySelector<HTMLParagraphElement>("#stream")!;
const message = document.querySelector<HTMLParagraphElement>("#message")!;
const watch = document.querySelector<HTMLButtonElement>("#watch")!;
const controls = document.querySelector<HTMLDivElement>("#controls")!;
const quiet = document.querySelector<HTMLInputElement>("#quiet")!;
const stop = document.querySelector<HTMLButtonElement>("#stop")!;

let tab: TabState | null = null;
let tabId = -1;
let result: FollowResult | undefined;

function describe(state: ConnectionState): string {
  if (state.status === "disconnected") return "This browser isn't connected to Stakeout.";
  const who = state.email ? `Connected as ${state.email}` : "Connected";
  return state.status === "connected" ? who : `${who}. Can't reach Stakeout right now.`;
}

const tell = (request: Message) => browser.runtime.sendMessage(request);

async function render(): Promise<void> {
  const capture = await stored();
  const view = popupView({ tab, tabId, result, ...capture });
  stream.textContent = view.stream;
  // Rewriting the same text would have a screen reader announce it again.
  if (message.textContent !== view.message) message.textContent = view.message;
  watch.textContent = view.watch;
  watch.hidden = !view.watch;
  controls.hidden = !view.capturing;
}

async function readTab(): Promise<void> {
  const [active] = await browser.tabs.query({ active: true, currentWindow: true });
  tabId = active!.id!;
  try {
    tab = await browser.tabs.sendMessage(tabId, { type: "stakeout:tab" });
  } catch {
    tab = null;
  }
  await render();
}

async function start(): Promise<void> {
  if (tab?.status !== "ready") return;
  watch.disabled = true;
  result = (await tell({ type: "stakeout:watch", tabId, stream: tab.stream })) as FollowResult;
  watch.disabled = false;
  await render();
}

connect.addEventListener("click", () => void startConnect());
watch.addEventListener("click", () => void start());
stop.addEventListener("click", () => void tell({ type: "stakeout:stop" }).then(render));
quiet.addEventListener("change", () => void tell({ type: "stakeout:quiet", quiet: quiet.checked }));

void loadState().then(async (state) => {
  status.textContent = describe(state);
  connect.hidden = state.status !== "disconnected";
  if (state.status === "disconnected") return;
  quiet.checked = !!(await browser.storage.local.get("quiet"))["quiet"];
  await readTab();
  section.hidden = false;
  setInterval(() => void readTab(), 1000);
});
