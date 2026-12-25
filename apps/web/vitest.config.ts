import { fileURLToPath } from "node:url";

import react from "@vitejs/plugin-react";
import { configDefaults, defineConfig } from "vitest/config";

const path = (relative: string) => fileURLToPath(new URL(relative, import.meta.url));

export default defineConfig({
  plugins: [react()],
  // `server-only` throws outside a React Server Components bundle.
  resolve: { alias: { "@": path("."), "server-only": path("./tests/server-only.ts") } },
  test: { environment: "jsdom", exclude: [...configDefaults.exclude, "e2e/**"] },
});
