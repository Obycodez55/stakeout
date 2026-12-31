import { createClient } from "@stakeout/api-client";
import { browser } from "wxt/browser";

export type ConnectionState =
  | { status: "disconnected" }
  | { status: "connected"; email: string | null }
  | { status: "unreachable"; email: string | null };

interface Stored {
  key?: string;
  email?: string | null;
}

export async function startConnect(): Promise<void> {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  const nonce = btoa(String.fromCharCode(...bytes))
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replaceAll("=", "");
  // Outlives the background worker, which Chrome stops while the user is still on the page.
  await browser.storage.session.set({ nonce });
  await browser.tabs.create({ url: `${__WEB_ORIGIN__}/extension/connect#${nonce}` });
}

let last: Promise<unknown> = Promise.resolve();

/** Answers a message from a web page; `connect` hands over this browser's key. */
export function handleWebMessage(
  message: unknown,
  origin: string | undefined,
): Promise<{ ok: boolean }> {
  // One at a time, or two messages could both use the nonce before either removes it.
  const answer = last.then(async () => ({ ok: await accept(message, origin) }));
  last = answer.catch(() => {});
  return answer;
}

async function accept(message: unknown, origin: string | undefined): Promise<boolean> {
  if (origin !== __WEB_ORIGIN__) return false;
  const { type, nonce, key } = (message ?? {}) as Record<string, unknown>;
  if (type === "ping") return true;
  if (type !== "connect" || typeof nonce !== "string" || typeof key !== "string") return false;
  const made = await browser.storage.session.get<{ nonce?: string }>("nonce");
  if (nonce !== made.nonce) return false;
  await browser.storage.session.remove("nonce");
  await browser.storage.local.remove("email");
  await browser.storage.local.set({ key });
  return true;
}

/** Swaps the key for a token each time, so a disconnect in Settings shows at once. */
export async function loadState(): Promise<ConnectionState> {
  const { key, email = null } = await browser.storage.local.get<Stored>(["key", "email"]);
  if (!key) return { status: "disconnected" };
  const unreachable = { status: "unreachable", email } as const;
  try {
    let token: string | null = null;
    const api = createClient(() => token, { baseUrl: __API_URL__ });
    const swap = await api.POST("/v1/browsers/token", { body: { key } });
    if (swap.response.status === 401) {
      await forget(key);
      return { status: "disconnected" };
    }
    if (!swap.data) return unreachable;
    token = swap.data.token;
    const me = await api.GET("/v1/me");
    if (!me.data) return unreachable;
    await browser.storage.local.set({ email: me.data.email });
    return { status: "connected", email: me.data.email };
  } catch {
    return unreachable;
  }
}

async function forget(key: string): Promise<void> {
  const stored = await browser.storage.local.get<Stored>("key");
  if (stored.key === key) await browser.storage.local.remove(["key", "email"]);
}
