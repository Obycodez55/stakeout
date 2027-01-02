import { expect, type BrowserContext, type Page } from "@playwright/test";

import { popup, pressConnect, test } from "./extension-browser";
import { freshEmail, signIn } from "./sign-in";

// A browser that closes leaves its capture session open, so each run watches streams of its own.
const RUN = crypto.randomUUID().slice(0, 8);
const YOUTUBE = `https://www.youtube.com/watch?v=e2e${RUN}`;
const TWITCH = `https://www.twitch.tv/e2e_channel_${RUN}`;
const WATCHING = "Your browser is watching for everyone following this stream.";

// A moving picture drawn in the page, so the player's time advances with no media file.
const PLAY = `
  const canvas = document.createElement("canvas");
  const pen = canvas.getContext("2d");
  setInterval(() => pen.fillRect(Math.random() * 300, 0, 9, 9), 100);
  const video = document.querySelector("video");
  video.srcObject = canvas.captureStream(10);
  video.play();
`;

const PAGES = {
  youtube: `<!doctype html><title>Local - YouTube</title>
    <div id="movie_player">
      <video class="html5-main-video" autoplay></video>
      <div class="ytp-time-display ytp-live"></div>
    </div>
    <ytd-watch-metadata><h1>A local live stream</h1></ytd-watch-metadata>
    <script>
      ${PLAY}
      window.behind = 0;
      document.querySelector("#movie_player").getProgressState =
        () => ({ current: 5000 - window.behind, seekableEnd: 5000 });
    </script>`,
  twitch: `<!doctype html><title>Local - Twitch</title>
    <div class="video-player"><video autoplay></video></div>
    <h1>LocalChannel</h1>
    <p data-a-target="stream-title">a local live stream</p>
    <span class="live-time">1:00</span>
    <script>${PLAY}</script>`,
};

async function serveLocalPages(context: BrowserContext): Promise<void> {
  for (const [site, body] of Object.entries(PAGES)) {
    await context.route(`https://www.${site === "twitch" ? "twitch.tv" : "youtube.com"}/**`, (r) =>
      r.fulfill({ contentType: "text/html", body }),
    );
  }
}

/** Opens the popup behind `stream`, so that it reads that tab as the active one. */
async function popupBeside(context: BrowserContext, stream: Page): Promise<Page> {
  const toolbar = await popup(context);
  await stream.bringToFront();
  return toolbar;
}

async function connectedTab(context: BrowserContext, address: string): Promise<Page> {
  await serveLocalPages(context);
  const web = await context.newPage();
  await signIn(web, freshEmail());
  const connect = await pressConnect(context);
  await connect.getByRole("button", { name: "Connect this browser" }).click();
  await expect(connect.getByRole("status")).toHaveText("Connected. You can close this tab.");
  const stream = await context.newPage();
  await stream.goto(address);
  return stream;
}

const player = (stream: Page, change: string) =>
  stream.evaluate(`{ const video = document.querySelector("video"); ${change} }`);

test("shows a YouTube stream, says what's wrong with it, and follows it", async ({ context }) => {
  const stream = await connectedTab(context, YOUTUBE);
  const toolbar = await popupBeside(context, stream);
  const message = toolbar.locator("#message");
  const watch = toolbar.getByRole("button", { name: "Watch this for me" });

  await expect(toolbar.locator("#stream")).toHaveText("A local live stream · YouTube");
  await expect(watch).toBeVisible();

  await player(stream, "video.pause()");
  await expect(message).toHaveText("Paused. Press play and go back to live.");
  await expect(watch).toBeHidden();

  await player(stream, "video.play(); video.muted = true");
  await expect(message).toHaveText("The player is muted. Unmute it.");

  await player(stream, "video.muted = false; window.behind = 120");
  await expect(message).toHaveText("You're behind the live stream. Go back to live.");

  await player(stream, "window.behind = 0");
  await player(stream, 'document.querySelector("#movie_player").classList.add("ad-showing")');
  await expect(message).toHaveText("An ad is playing. Wait for it to end.");

  await player(stream, 'document.querySelector("#movie_player").classList.remove("ad-showing")');
  await watch.click();
  await expect(message).toHaveText(WATCHING, { timeout: 20_000 });
  await expect(watch).toBeHidden();
});

test("follows the tab through a change of page without a reload", async ({ context }) => {
  const stream = await connectedTab(context, TWITCH);
  const toolbar = await popupBeside(context, stream);
  const title = toolbar.locator("#stream");
  const message = toolbar.locator("#message");
  const watch = toolbar.getByRole("button", { name: "Watch this for me" });

  await expect(title).toHaveText("LocalChannel: a local live stream · Twitch");
  await watch.click();
  await expect(message).toHaveText(WATCHING, { timeout: 20_000 });

  await stream.evaluate(() => {
    history.pushState({}, "", `${location.pathname}_two`);
    document.querySelector("h1")!.textContent = "AnotherOne";
  });
  // It goes on naming what it captures, and offers the tab's new stream instead.
  await expect(title).toHaveText("LocalChannel: a local live stream · Twitch");
  await expect(message).toHaveText(
    "The tab isn't showing this stream. Go back to it. Nothing is being sent.",
  );

  await toolbar.getByRole("button", { name: "Switch to this tab's stream" }).click();
  await expect(title).toHaveText("AnotherOne: a local live stream · Twitch");
  await expect(message).toHaveText(WATCHING, { timeout: 20_000 });

  await toolbar.getByRole("button", { name: "Stop watching" }).click();
  await expect(watch).toBeVisible();
  await expect(message).toHaveText("");

  await stream.evaluate(() => history.pushState({}, "", "/directory"));
  await expect(message).toHaveText("Open a live stream on YouTube or Twitch.");
  await expect(title).toHaveText("");
});

test("on any other tab it says what to open", async ({ context }) => {
  const stream = await connectedTab(context, "/signin");
  const toolbar = await popupBeside(context, stream);

  await expect(toolbar.locator("#message")).toHaveText(/If this tab is one, reload it\.$/);
  await expect(toolbar.getByRole("button", { name: "Watch this for me" })).toBeHidden();
});
