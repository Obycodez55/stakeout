const REFRESH_AHEAD_MS = 60_000;

interface Options {
  fetch?: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
  now?: () => number;
  onSignedOut: () => void;
}

// Memory only: a token in storage would outlive the tab and be readable by any script.
export function createTokenStore({
  fetch = (...args) => globalThis.fetch(...args),
  now = Date.now,
  onSignedOut,
}: Options) {
  let current: { token: string; expiresAt: number } | null = null;
  let pending: Promise<string | null> | null = null;

  async function load() {
    const response = await fetch("/api/token", { cache: "no-store" });
    if (response.status === 401) {
      current = null;
      onSignedOut();
      return null;
    }
    if (!response.ok) throw new Error(`Couldn't get a token (${response.status})`);
    const { token, expires_at } = await response.json();
    current = { token, expiresAt: Date.parse(expires_at) };
    return current.token;
  }

  function refresh() {
    pending ??= load().finally(() => (pending = null));
    return pending;
  }

  async function getToken() {
    if (current && current.expiresAt - now() > REFRESH_AHEAD_MS) return current.token;
    return refresh();
  }

  async function authorizedFetch(request: Request) {
    const retry = request.clone();
    const sentWith = request.headers.get("Authorization");
    const response = await fetch(request);
    if (response.status !== 401) return response;
    // Another request may already have replaced the token this one was sent with.
    const replaced = current && sentWith !== `Bearer ${current.token}`;
    const token = replaced ? await getToken() : await refresh();
    if (!token) return response;
    retry.headers.set("Authorization", `Bearer ${token}`);
    return fetch(retry);
  }

  return { getToken, fetch: authorizedFetch };
}
