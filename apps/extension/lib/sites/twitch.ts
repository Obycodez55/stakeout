import type { Site } from "./types";

const CHANNEL = /^\/(\w{1,25})\/?$/;
const RECORDING = /^\/(videos\/\d+|\w+\/(video|v|clip)\/)/;
const NOT_CHANNELS = new Set(
  "directory downloads drops following friends inventory jobs p prime search settings store subscriptions turbo videos wallet".split(
    " ",
  ),
);
const AD = '[data-a-target="video-ad-label"], [data-a-target="video-ad-countdown"]';

const text = (document: Document, selector: string) =>
  document.querySelector(selector)?.textContent?.trim();

export const twitch: Site = (document, address) => {
  if (address.hostname !== "www.twitch.tv") return null;
  if (RECORDING.test(address.pathname)) return "recording";
  const channel = CHANNEL.exec(address.pathname)?.[1]?.toLowerCase();
  if (!channel || NOT_CHANNELS.has(channel)) return null;
  const name = text(document, "h1") || channel;
  const own = text(document, '[data-a-target="stream-title"]');
  return {
    stream: {
      platform: "twitch",
      url: `https://www.twitch.tv/${channel}`,
      title: own ? `${name}: ${own}` : name,
    },
    video: document.querySelector<HTMLVideoElement>(".video-player video"),
    ad: !!document.querySelector(AD),
    // An offline channel plays recordings in the same player, without the uptime clock.
    live: !!document.querySelector(".live-time"),
    // A channel page has nothing to rewind, so being on it is being at the live edge.
    edge: () => null,
  };
};
