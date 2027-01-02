/** Fixed by the public key in the extension's manifest. */
export const EXTENSION_ID = "mmclnfjciahmclbpplficbmippeehekm";

type Message = { type: "ping" } | { type: "connect"; nonce: string; key: string };

interface Runtime {
  lastError?: unknown;
  sendMessage?: (id: string, message: Message, reply: (answer?: { ok: boolean }) => void) => void;
}

/** The extension's answer, or null when it isn't installed in this browser. */
export function askExtension(message: Message): Promise<{ ok: boolean } | null> {
  const runtime = (window as { chrome?: { runtime?: Runtime } }).chrome?.runtime;
  return new Promise((resolve) => {
    if (!runtime?.sendMessage) return resolve(null);
    runtime.sendMessage(EXTENSION_ID, message, (answer) => {
      // Chrome logs an unread error when nothing is listening.
      void runtime.lastError;
      resolve(answer ?? null);
    });
  });
}
