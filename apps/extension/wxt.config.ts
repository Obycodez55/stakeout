import { defineConfig } from "wxt";

const web = new URL(process.env.AUTH_URL || "http://localhost:3000");
const api = new URL(process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000");

// Match patterns take no port, so these cover the host and the code checks the exact origin.
const pattern = (url: URL) => `${url.protocol}//${url.hostname}/*`;

export default defineConfig({
  imports: false,
  vite: () => ({
    define: {
      __WEB_ORIGIN__: JSON.stringify(web.origin),
      __API_URL__: JSON.stringify(api.href.replace(/\/$/, "")),
    },
  }),
  manifest: {
    name: "Stakeout",
    description:
      "Watches a YouTube or Twitch stream you open, by its sound, for your Stakeout account.",
    // Fixes the extension's id on every machine; the web app sends its key to that id only.
    key: "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAweW8TkIu5/SZj+NOfnANwGiu6eNMFX1JWKRfVXcOBwmxyxy4JBPO2E7W5b8Yil5IHsJqhqr852d7ZFBXg0tQF/cqOluCataa9FVeMqSkNK5G2IkrThx6TLg1t1975976SCUhQTxlkqyVPZXoFzwbTEbYvlpSPlFIi+7KwR8c1PXs4znYRzx8Cod4M9L/3ka8K6EzrXjoGYJM4J52DUCpezKNxauODs5Lz6SwjsMB8Lm8waPBIEw1tw3gV6pywCEnpCWV1nBpqWSbHMSabiCR/s3ao5QMm9zAxTNerrJeci2bydk6SS+BsJSQblnwLOf/45iAcSfiXYdlherXE1dGFwIDAQAB", // gitleaks:allow (a public key)
    permissions: [
      "storage", // the browser's key, quiet mode and what is being watched
      "tabCapture", // the sound of the tab, after the user's click
      "offscreen", // a page to hold the capture, since the background worker is stopped when idle
      "notifications", // to say why capture stopped while the user was elsewhere
    ],
    host_permissions: [pattern(api)],
    externally_connectable: { matches: [pattern(web)] },
  },
});
