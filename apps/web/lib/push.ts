import { errorMessage } from "./api-error";
import { api } from "./browser-api";

export type PushState = "on" | "off" | "ios-install" | "unsupported";

function onIos() {
  // iPadOS calls itself a Mac, but Macs have no touch screen.
  return (
    /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1)
  );
}

const installed = () =>
  window.matchMedia("(display-mode: standalone)").matches ||
  (navigator as { standalone?: boolean }).standalone === true;

const supported = () =>
  "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;

async function pushManager() {
  return (await navigator.serviceWorker.ready).pushManager;
}

async function register(subscription: PushSubscription) {
  const { endpoint, keys } = subscription.toJSON();
  const { error, response } = await api.POST("/v1/push/subscriptions", {
    body: { endpoint: endpoint!, keys: { p256dh: keys!.p256dh, auth: keys!.auth } },
  });
  if (!response.ok) throw new Error(errorMessage(error));
}

export async function pushState(): Promise<PushState> {
  if (onIos() && !installed()) return "ios-install";
  if (!supported()) return "unsupported";
  const subscription = await (await pushManager()).getSubscription();
  if (!subscription || Notification.permission !== "granted") return "off";
  // The server may have dropped it, or hold it for whoever was signed in here before.
  await register(subscription).catch(() => {});
  return "on";
}

export async function enablePush() {
  // First, because Safari only asks while the tap that led here is still being handled.
  if ((await Notification.requestPermission()) !== "granted") {
    throw new Error("Notifications are blocked. Allow them in your browser's settings.");
  }
  const { data, error } = await api.GET("/v1/push/key");
  if (!data) throw new Error(errorMessage(error));
  const manager = await pushManager();
  // A subscription made with an older server key can't be reused.
  await (await manager.getSubscription())?.unsubscribe();
  const subscription = await manager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: bytes(data.key),
  });
  try {
    await register(subscription);
  } catch (failure) {
    await subscription.unsubscribe();
    throw failure;
  }
}

export async function disablePush() {
  const subscription = await (await pushManager()).getSubscription();
  if (!subscription) return;
  const { error, response } = await api.DELETE("/v1/push/subscriptions", {
    body: { endpoint: subscription.endpoint },
  });
  if (!response.ok) throw new Error(errorMessage(error));
  await subscription.unsubscribe();
}

function bytes(base64url: string) {
  const base64 = base64url.replace(/-/g, "+").replace(/_/g, "/");
  return Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
}

// Otherwise the next person at this browser keeps getting these alerts.
async function dropSubscription() {
  if (!supported()) return;
  // Not `ready`, which never resolves without a service worker.
  const registration = await navigator.serviceWorker.getRegistration();
  const subscription = await registration?.pushManager.getSubscription();
  if (!subscription) return;
  await subscription.unsubscribe();
  await api.DELETE("/v1/push/subscriptions", { body: { endpoint: subscription.endpoint } });
}

export async function signOutHere(signOut: () => Promise<void>) {
  // The server drops a dead subscription by itself, so a failure here mustn't block signing out.
  await dropSubscription().catch(() => {});
  await signOut();
}
