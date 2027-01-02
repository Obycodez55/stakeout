// What the background worker does: Chrome only lets it start a capture, keep the extension's
// storage and show the badge, while the offscreen document holds the capture itself.
import { browser } from "wxt/browser";

import { followStream, type FollowResult } from "./connection";
import type { Message } from "./messages";
import { badge, OFFLINE, stopMessage, type Ended, type Watch } from "./popup";
import type { Stream } from "./sites";

export interface Stored {
  watch?: Watch | null;
  ended?: Ended | null;
}

export const stored = () => browser.storage.session.get<Stored>(["watch", "ended"]);

const OFFSCREEN = "/offscreen.html";

const toOffscreen = (message: Message) => browser.runtime.sendMessage(message);

async function hasOffscreen(): Promise<boolean> {
  return (await browser.runtime.getContexts({ contextTypes: ["OFFSCREEN_DOCUMENT"] })).length > 0;
}

async function openOffscreen(): Promise<void> {
  if (await hasOffscreen()) return;
  await browser.offscreen.createDocument({
    url: OFFSCREEN,
    reasons: ["USER_MEDIA"],
    justification: "Holds the capture of the tab's sound and plays it back.",
  });
}

export function report(tabId: number, on: boolean): void {
  // a tab with no content script has nothing to report
  void browser.tabs.sendMessage(tabId, { type: "stakeout:report", report: on }).catch(() => {});
}

// The old capture's connection can finish closing while the next one starts, and its document,
// idle by then, must not be closed under the new one.
let starting = false;

export async function watch(tabId: number, stream: Stream): Promise<FollowResult> {
  const followed = await followStream(stream.url);
  if (!followed.streamId) return followed;
  starting = true;
  try {
    const before = (await stored()).watch;
    // Chrome won't capture a tab twice, so the capture already running ends first.
    if (before && (await hasOffscreen())) await toOffscreen({ type: "stakeout:end", reason: null });
    await openOffscreen();
    const mediaStreamId = await browser.tabCapture.getMediaStreamId({ targetTabId: tabId });
    const { quiet = false } = await browser.storage.local.get<{ quiet?: boolean }>("quiet");
    await browser.storage.session.remove("ended");
    const failed = await toOffscreen({
      type: "stakeout:capture",
      mediaStreamId,
      streamId: followed.streamId,
      stream,
      tabId,
      quiet,
    });
    if (failed) throw new Error(String(failed));
    report(tabId, true);
    return followed;
  } catch (error) {
    const why = error instanceof Error ? error.message : String(error);
    return { url: stream.url, refused: `Chrome wouldn't capture this tab: ${why}` };
  } finally {
    starting = false;
  }
}

export async function end(reason: string | null): Promise<void> {
  if (await hasOffscreen()) await toOffscreen({ type: "stakeout:end", reason });
}

export async function setQuiet(quiet: boolean): Promise<void> {
  await browser.storage.local.set({ quiet });
  if (await hasOffscreen()) await toOffscreen({ type: "stakeout:volume", quiet });
}

async function notify(title: string, message: string): Promise<void> {
  await browser.notifications.create({
    type: "basic",
    iconUrl: browser.runtime.getURL("/icon/128.png"),
    title,
    message,
  });
}

export async function offline(): Promise<void> {
  await notify("Stakeout is offline", OFFLINE);
}

/** Keeps what the popup, the badge and the user are told in step with the offscreen document. */
export async function watching(now: Watch | null, ended?: Ended): Promise<void> {
  const before = (await stored()).watch;
  await browser.storage.session.set({ watch: now, ...(ended ? { ended } : {}) });
  const { text, colour } = badge(now?.status ?? null);
  await browser.action.setBadgeText({ text });
  await browser.action.setBadgeBackgroundColor({ color: colour });
  if (before && before.tabId !== now?.tabId) report(before.tabId, false);
  if (ended) await notify("Stakeout stopped watching", stopMessage(ended.reason));
}

export async function idle(): Promise<void> {
  if (starting || (await stored()).watch || !(await hasOffscreen())) return;
  await browser.offscreen.closeDocument();
}
