import { defineConfig } from "vitest/config";
import { WxtVitest } from "wxt/testing/vitest-plugin";

export default defineConfig({
  define: {
    __WEB_ORIGIN__: JSON.stringify("http://localhost:3000"),
    __API_URL__: JSON.stringify("http://localhost:8000"),
  },
  plugins: [WxtVitest()],
});
