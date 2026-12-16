import { defineConfig, devices } from "@playwright/test";

// Ports of its own, so a running `just dev` doesn't get in the way.
const webPort = process.env.E2E_WEB_PORT ?? "3100";
const apiPort = process.env.E2E_API_PORT ?? "8100";
const web = `http://localhost:${webPort}`;
const api = `http://localhost:${apiPort}`;

export const env = {
  DATABASE_URL:
    process.env.DATABASE_URL ?? "postgresql://stakeout:stakeout@localhost:5432/stakeout",
  REDIS_URL: process.env.REDIS_URL ?? "redis://localhost:6379/0",
  S3_ENDPOINT: process.env.S3_ENDPOINT ?? "http://localhost:9000",
  S3_ACCESS_KEY: process.env.S3_ACCESS_KEY ?? "stakeout",
  S3_SECRET_KEY: process.env.S3_SECRET_KEY ?? "stakeout-dev-secret",
  S3_BUCKET: process.env.S3_BUCKET ?? "stakeout-media",
  AUTH__JWT_SECRET: "end-to-end-only-jwt-secret-not-for-real-use",
  AUTH_SECRET: "end-to-end-only-cookie-secret-not-for-real-use",
  AUTH_URL: web,
  API__CORS_ORIGINS: web,
  NEXT_PUBLIC_API_URL: api,
  EMAIL__SMTP_URL: process.env.EMAIL__SMTP_URL ?? "smtp://localhost:1025",
  EMAIL__FROM: "Stakeout <signin@stakeout.localhost>",
  MODELS__PROFILE: "local",
  // Only the link is built here; nothing talks to Telegram.
  TELEGRAM__BOT_USERNAME: "stakeout_e2e_bot",
  NEXT_TELEMETRY_DISABLED: "1",
};

// `just dev` serves the API on a fixed port, so it's started here through the app factory.
const serveApi = [
  "import uvicorn",
  "from stakeout_api.app import create_app",
  "from stakeout_shared.settings import get_settings",
  `uvicorn.run(create_app(get_settings()), port=${apiPort}, timeout_graceful_shutdown=1)`,
].join("; ");

export default defineConfig({
  testDir: "./e2e",
  forbidOnly: !!process.env.CI,
  use: { baseURL: web, trace: "retain-on-failure" },
  projects: [{ name: "chromium", use: devices["Desktop Chrome"] }],
  webServer: [
    {
      command: `uv run python -c '${serveApi}'`,
      url: `${api}/health`,
      cwd: "../..",
      env,
      timeout: 60_000,
    },
    {
      command: `pnpm exec next build && pnpm exec next start --port ${webPort}`,
      url: `${web}/signin`,
      env,
      timeout: 240_000,
    },
  ],
});
