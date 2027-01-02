import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { readFileSync } from "node:fs";

import { expect, type BrowserContext, type Page } from "@playwright/test";

import { env } from "../playwright.config";
import { popup, pressConnect, test } from "./extension-browser";
import { freshEmail, signIn } from "./sign-in";

const VIDEO_ID = `e2e${crypto.randomUUID().slice(0, 8)}`;
const LIVE = `https://www.youtube.com/watch?v=${VIDEO_ID}`;
const STREAM_ID = `yt:${VIDEO_ID}`;
const WATCHING = "Your browser is watching for everyone following this stream.";

const PAGE = `<!doctype html><title>Local - YouTube</title>
  <div id="movie_player">
    <video class="html5-main-video" src="/live.mp4" autoplay></video>
    <div class="ytp-time-display ytp-live"></div>
  </div>
  <ytd-watch-metadata><h1>A local live stream</h1></ytd-watch-metadata>
  <script>
    document.querySelector("#movie_player").getProgressState =
      () => ({ current: 5000, seekableEnd: 5000 });
  </script>`;

let recording: Buffer;
let workers: ChildProcess;

test.beforeAll(async ({}, info) => {
  // a rising tone in an MP4, long enough that the test never reaches its end
  const file = info.outputPath("live.mp4");
  execFileSync("ffmpeg", [
    ..."-v error -y -f lavfi -i testsrc=size=64x64:rate=10 -f lavfi".split(" "),
    ...["-i", "aevalsrc=0.4*sin(2*PI*(200*t+t*t)):s=48000", "-t", "180"],
    ..."-c:v libx264 -pix_fmt yuv420p -c:a aac -b:a 64k -movflags +faststart".split(" "),
    file,
  ]);
  recording = readFileSync(file);

  workers = spawn("uv", ["run", "python", "apps/web/e2e/workers.py"], {
    cwd: "../..",
    env: { ...process.env, ...env },
    stdio: ["ignore", "pipe", "inherit"],
    // its own group, so that stopping it also stops the Python under uv
    detached: true,
  });
  await new Promise<void>((resolve, reject) => {
    workers.stdout!.on("data", (data) => String(data).includes("ready") && resolve());
    workers.on("exit", (code) => reject(new Error(`the workers exited with ${code}`)));
  });
});

test.afterAll(() => {
  if (workers?.exitCode === null) process.kill(-workers.pid!);
});

const segments = (): [seq: number, samples: number, loudness: number][] =>
  JSON.parse(
    execFileSync("uv", ["run", "python", "apps/web/e2e/segments.py", STREAM_ID], {
      cwd: "../..",
      env: { ...process.env, ...env },
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    })
      .trim()
      .split("\n")
      .at(-1)!,
  );

const inExtension = async <T>(context: BrowserContext, code: string): Promise<T> => {
  const [worker] = context.serviceWorkers();
  return (worker ?? (await context.waitForEvent("serviceworker"))).evaluate(code) as Promise<T>;
};

async function serveLive(context: BrowserContext): Promise<void> {
  await context.route("https://www.youtube.com/**", (route) =>
    new URL(route.request().url()).pathname === "/live.mp4"
      ? route.fulfill({ contentType: "video/mp4", body: recording })
      : route.fulfill({ contentType: "text/html", body: PAGE }),
  );
}

/** A connected browser with the local live stream open and the popup reading it. */
async function watchingTab(context: BrowserContext) {
  await serveLive(context);
  const web = await context.newPage();
  await signIn(web, freshEmail());
  const connect = await pressConnect(context);
  await connect.getByRole("button", { name: "Connect this browser" }).click();
  await expect(connect.getByRole("status")).toHaveText("Connected. You can close this tab.");
  const stream = await context.newPage();
  await stream.goto(LIVE);
  const toolbar = await popup(context);
  await stream.bringToFront();
  await toolbar.getByRole("button", { name: "Watch this for me" }).click();
  return { web, stream, toolbar };
}

async function timelineOf(web: Page): Promise<void> {
  const { token } = await (await web.request.get("/api/token")).json();
  const follows = await web.request.get(`${env.NEXT_PUBLIC_API_URL}/v1/follows`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  await web.goto(`/streams/${(await follows.json()).items[0].stream.id}`);
}

test("captures a tab's sound into a timeline, in normal and quiet mode", async ({ context }) => {
  test.setTimeout(120_000);
  const { web, stream, toolbar } = await watchingTab(context);
  const message = toolbar.locator("#message");

  await expect(message).toHaveText(WATCHING, { timeout: 20_000 });
  expect(await inExtension(context, "chrome.action.getBadgeText({})")).toBe("ON");

  await toolbar.getByLabel("Quiet mode").check();
  const beforeQuiet = segments().length;
  await expect.poll(() => segments().length, { timeout: 20_000 }).toBeGreaterThan(beforeQuiet + 1);

  await stream.evaluate(() => document.querySelector("video")!.pause());
  await expect(message).toHaveText(
    "Paused. Press play and go back to live. Nothing is being sent.",
  );
  expect(await inExtension(context, "chrome.action.getBadgeText({})")).toBe("!");
  const paused = segments().length;
  await stream.waitForTimeout(11_000);
  expect(segments()).toHaveLength(paused);

  await stream.evaluate(() => document.querySelector("video")!.play());
  await expect(message).toHaveText(WATCHING, { timeout: 20_000 });

  await stream.waitForTimeout(2000);
  await toolbar.getByRole("button", { name: "Stop watching" }).click();
  await expect(toolbar.getByRole("button", { name: "Watch this for me" })).toBeVisible();

  // Whole 5 s chunks and one shorter last one, numbered without gaps, none of them silent.
  await expect.poll(() => segments().at(-1)![1]).toBeLessThan(80_000);
  const sent = segments();
  expect(sent.map(([seq]) => seq)).toEqual(sent.map((_, i) => i));
  expect(sent.slice(0, -1).map(([, samples]) => samples)).toEqual(
    Array(sent.length - 1).fill(80_000),
  );
  expect(Math.min(...sent.map(([, , loudness]) => loudness))).toBeGreaterThan(1000);

  await timelineOf(web);
  await expect(web.getByRole("heading", { name: "A tone plays" }).first()).toBeVisible({
    timeout: 20_000,
  });
});

test("says why capture stopped when the tab closes", async ({ context }) => {
  const { stream, toolbar } = await watchingTab(context);
  await expect(toolbar.locator("#message")).toHaveText(WATCHING, { timeout: 20_000 });

  await stream.close();

  await expect
    .poll(() => inExtension(context, "chrome.storage.session.get('ended')"))
    .toEqual({ ended: { url: LIVE, reason: "tab_closed" } });
  expect(
    Object.keys(await inExtension<object>(context, "chrome.notifications.getAll()")),
  ).toHaveLength(1);
});
