import { browser } from "wxt/browser";

import { encodeChunk } from "../../lib/encode";
import { Link, type Socket, type Token } from "../../lib/link";
import { SoundMemory, SAMPLE_RATE } from "../../lib/memory";
import type { Message } from "../../lib/messages";
import type { Watch } from "../../lib/popup";
import { Rules } from "../../lib/rules";
import type { Stream } from "../../lib/sites";

type Start = Extract<Message, { type: "stakeout:capture" }>;

// How long the background has to say the tab closed, before the ended track speaks for itself.
const TAB_CLOSED_WAIT_MS = 500;

interface Capture {
  tabId: number;
  stream: Stream;
  media: MediaStream;
  audio: AudioContext[];
  volume: GainNode;
  memory: SoundMemory;
  rules: Rules;
  timer: ReturnType<typeof setInterval>;
}

let current: Capture | null = null;
let published = "";

const tell = (message: Message) => browser.runtime.sendMessage(message);

const link = new Link({
  connect: () =>
    new WebSocket(`${__API_URL__.replace(/^http/, "ws")}/v1/ingest`) as unknown as Socket,
  token: () => tell({ type: "stakeout:token" }) as Promise<Token>,
  encode: encodeChunk,
  connected: (connected) => {
    current?.rules.connected(connected);
    publish();
  },
  acked: () => {
    current?.rules.acked();
    publish();
  },
  stopped: (reason) => finish(reason),
  idle: () => {
    if (!current) void tell({ type: "stakeout:idle" });
  },
});

function publish(): void {
  const watch: Watch | null = current && {
    tabId: current.tabId,
    stream: current.stream,
    status: current.rules.status(),
  };
  const next = JSON.stringify(watch);
  if (next === published) return;
  published = next;
  void tell({ type: "stakeout:watching", watch });
}

/** Ends the capture; `reason` is null where the user asked for it. */
function finish(reason: string | null): void {
  const ending = current;
  if (!ending) return;
  current = null;
  clearInterval(ending.timer);
  ending.memory.finish();
  for (const track of ending.media.getTracks()) track.stop();
  for (const context of ending.audio) void context.close();
  link.end();
  published = JSON.stringify(null);
  const ended = reason === null ? undefined : { url: ending.stream.url, reason };
  void tell({ type: "stakeout:watching", watch: null, ended });
}

function tick(capture: Capture): void {
  const { end, notify } = capture.rules.tick();
  if (end) return finish(end);
  if (notify) void tell({ type: "stakeout:offline" });
  if (!capture.rules.usable) capture.memory.report(false);
  publish();
}

async function start(request: Start): Promise<void> {
  finish(null);
  const media = await navigator.mediaDevices.getUserMedia({
    audio: {
      // Chrome's own way of naming the tab, which the standard types don't have
      mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: request.mediaStreamId },
    } as MediaTrackConstraints,
  });

  // Capturing a tab mutes it, so its sound is played back here, at the device's own rate.
  const playback = new AudioContext();
  const volume = playback.createGain();
  volume.gain.value = request.quiet ? 0 : 1;
  playback.createMediaStreamSource(media).connect(volume).connect(playback.destination);

  const resampling = new AudioContext({ sampleRate: SAMPLE_RATE });
  await resampling.audioWorklet.addModule("/pcm-worklet.js");
  const samples = new AudioWorkletNode(resampling, "pcm");
  resampling.createMediaStreamSource(media).connect(samples);
  // a node with nowhere to go isn't run; this one puts out silence
  samples.connect(resampling.destination);

  const memory = new SoundMemory(() => Date.now());
  // the user could only press the button on a usable tab
  memory.report(true);
  const capture: Capture = {
    tabId: request.tabId,
    stream: request.stream,
    media,
    audio: [playback, resampling],
    volume,
    memory,
    rules: new Rules(request.stream.url, () => Date.now()),
    timer: setInterval(() => tick(capture), 1000),
  };
  current = capture;
  samples.port.onmessage = (event: MessageEvent<Int16Array>) => {
    if (current === capture) memory.push(event.data);
  };
  media.getAudioTracks()[0]!.onended = () =>
    setTimeout(() => {
      if (current === capture) finish("capture_ended");
    }, TAB_CLOSED_WAIT_MS);
  link.watch(request.streamId, memory);
  publish();
}

window.addEventListener("offline", () => link.offline());

browser.runtime.onMessage.addListener((received, sender, sendResponse) => {
  const message = received as Message;
  if (message.type === "stakeout:capture") {
    start(message).then(
      () => sendResponse(null),
      (error: Error) => sendResponse(error.message),
    );
    return true;
  }
  if (message.type === "stakeout:end") {
    finish(message.reason);
    sendResponse(null);
  } else if (message.type === "stakeout:volume") {
    if (current) current.volume.gain.value = message.quiet ? 0 : 1;
  } else if (message.type === "stakeout:state" && current && sender.tab?.id === current.tabId) {
    current.rules.report(message.state);
    current.memory.report(current.rules.usable);
    link.send();
    publish();
  }
});
