import type { IngestClientMessage } from "@stakeout/contracts/ingest_client_message";
import type { IngestServerMessage } from "@stakeout/contracts/ingest_server_message";

import type { Chunk, SoundMemory } from "./memory";

export type Token = { token: string; expiresAt: number } | "disconnected" | "unreachable";

export interface Socket {
  send(data: string | Uint8Array<ArrayBuffer>): void;
  close(): void;
  onopen: ((event?: unknown) => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
  onclose: ((event: { code: number }) => void) | null;
}

interface Options {
  connect: () => Socket;
  token: () => Promise<Token>;
  encode: (pcm: Int16Array) => Promise<Uint8Array>;
  connected: (connected: boolean) => void;
  /** A chunk of the stream being watched is on its timeline. */
  acked: () => void;
  /** The server won't take this browser's sound. */
  stopped: (reason: string) => void;
  /** Nothing is left to send. */
  idle: () => void;
}

/** One stream's sound on its way to the server, until the server has ended its session. */
interface Job {
  streamId: string;
  memory: SoundMemory;
  captureId: string | null;
  /** The server may hold a session for this job, so it has to be told to stop. */
  asked: boolean;
  ending: number | null;
  stopSent: boolean;
  /** The seqs sent on this connection and not answered yet. */
  sent: Set<number>;
  ahead: number;
}

const RETRY_SECONDS = [1, 2, 4, 8, 16, 30];
const RENEW_EARLY_MS = 60_000;
const ANSWER_WAIT_MS = 20_000;
const GIVE_UP_STOPPING_MS = 10 * 60_000;
const AHEAD_LIMIT = 3;

const HEADER_BYTES = 25;

function frame(captureId: string, chunk: Chunk, audio: Uint8Array): Uint8Array<ArrayBuffer> {
  const out = new Uint8Array(HEADER_BYTES + audio.length);
  const view = new DataView(out.buffer);
  out[0] = 1;
  const hex = captureId.replaceAll("-", "");
  for (let i = 0; i < 16; i++) out[1 + i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  view.setUint32(17, chunk.seq);
  view.setUint32(21, chunk.pcm.length);
  out.set(audio, HEADER_BYTES);
  return out;
}

/** The browser's one connection to `/v1/ingest`; packages/contracts/ingest.md describes it. */
export class Link {
  private jobs: Job[] = [];
  private socket: Socket | null = null;
  private ready = false;
  private attempts = 0;
  private retry: ReturnType<typeof setTimeout> | undefined;
  private renewal: ReturnType<typeof setTimeout> | undefined;
  private watchdog: ReturnType<typeof setInterval> | undefined;
  private waitingSince: number | null = null;
  private sending = Promise.resolve();

  constructor(private options: Options) {}

  /** Sends `memory` as the sound of a stream, once any earlier one has been stopped. */
  watch(streamId: string, memory: SoundMemory): void {
    this.endAll();
    this.jobs.push({
      streamId,
      memory,
      captureId: null,
      asked: false,
      ending: null,
      stopSent: false,
      sent: new Set(),
      ahead: 0,
    });
    this.advance();
  }

  /** No more sound comes: sends what is left and ends the session. */
  end(): void {
    this.endAll();
    this.advance();
  }

  /** Sends any chunk the memory has gained. */
  send(): void {
    this.advance();
  }

  offline(): void {
    if (this.socket) this.dropped(0);
  }

  private endAll(): void {
    for (const job of this.jobs) job.ending ??= Date.now();
  }

  private advance(): void {
    // what the server never heard of needs no stop
    while (this.jobs[0] && this.jobs[0].ending !== null && !this.jobs[0].asked) this.jobs.shift();
    const job = this.jobs[0];
    if (!job) return this.rest();
    if (job.ending !== null && Date.now() - job.ending > GIVE_UP_STOPPING_MS) {
      this.jobs.shift();
      return this.advance();
    }
    if (!this.socket) {
      if (this.retry === undefined) this.open();
      return;
    }
    if (!this.ready) return;
    if (!job.captureId) {
      if (this.waitingSince === null) this.start(job);
      return;
    }
    this.sending = this.sending.then(() => this.upload(job));
  }

  private open(): void {
    const socket = this.options.connect();
    this.socket = socket;
    socket.onopen = () => void this.authenticate(socket);
    socket.onmessage = (event) => this.heard(JSON.parse(event.data as string));
    socket.onclose = (event) => this.dropped(event.code);
    this.waitingSince = Date.now();
    this.watchdog = setInterval(() => {
      if (this.waitingSince !== null && Date.now() - this.waitingSince > ANSWER_WAIT_MS)
        this.dropped(0);
    }, 1000);
  }

  private async authenticate(socket: Socket): Promise<void> {
    const token = await this.options.token();
    if (socket !== this.socket) return;
    if (token === "disconnected") return this.fail("disconnected");
    if (token === "unreachable") {
      // a renewal can wait while the old token still works
      if (this.ready) this.renew(Date.now() + RENEW_EARLY_MS + 10_000);
      else this.dropped(0);
      return;
    }
    this.say({ type: "auth", token: token.token });
  }

  private renew(expiresAt: number): void {
    clearTimeout(this.renewal);
    const socket = this.socket!;
    const wait = Math.max(0, expiresAt - RENEW_EARLY_MS - Date.now());
    this.renewal = setTimeout(() => void this.authenticate(socket), wait);
  }

  private say(message: IngestClientMessage): void {
    this.socket!.send(JSON.stringify(message));
  }

  private start(job: Job): void {
    job.asked = true;
    this.waitingSince = Date.now();
    this.say({ type: "start", stream_id: job.streamId });
  }

  private async upload(job: Job): Promise<void> {
    const socket = this.socket;
    const captureId = job.captureId;
    const live = () =>
      socket !== null && socket === this.socket && job === this.jobs[0] && !!job.captureId;
    for (const chunk of job.memory.unanswered()) {
      if (job.sent.has(chunk.seq)) continue;
      const audio = await this.options.encode(chunk.pcm);
      if (!live() || job.captureId !== captureId) return;
      socket!.send(frame(captureId!, chunk, audio));
      job.sent.add(chunk.seq);
      this.waitingSince ??= Date.now();
    }
    if (job.ending !== null && !job.stopSent && live()) this.stop(job);
  }

  private stop(job: Job): void {
    job.stopSent = true;
    this.waitingSince ??= Date.now();
    this.say({ type: "stop", capture_id: job.captureId! });
  }

  private heard(message: IngestServerMessage): void {
    this.waitingSince = null;
    const job = this.jobs[0];
    if (message.type === "ready") {
      this.renew(Date.parse(message.expires_at));
      if (!this.ready) {
        this.ready = true;
        this.attempts = 0;
        this.options.connected(true);
      }
    } else if (!job) {
      return;
    } else if (message.type === "capture") {
      if (message.stream_id === job.streamId) job.captureId = message.capture_id;
    } else if (message.type === "ack") {
      if (message.capture_id !== job.captureId) return;
      job.ahead = 0;
      job.memory.answered(message.seq);
      job.sent.delete(message.seq);
      if (job.ending === null) this.options.acked();
    } else if (message.type === "ended") {
      if (message.capture_id !== job.captureId) return;
      if (job.ending !== null) this.jobs.shift();
      // stopped to start afresh
      else if (message.reason === "browser_stopped") this.restart(job);
      else return this.fail(message.reason);
    } else if (message.type === "refused") {
      return this.refused(job, message.reason, message.capture_id, message.seq);
    } else return;
    this.outstanding(job);
    this.advance();
  }

  // the watchdog runs only while something sent is unanswered
  private outstanding(job: Job | undefined): void {
    if (job && job === this.jobs[0] && (job.sent.size > 0 || job.stopSent))
      this.waitingSince = Date.now();
  }

  private restart(job: Job): void {
    job.captureId = null;
    job.stopSent = false;
    job.ahead = 0;
    job.sent.clear();
  }

  private refused(job: Job, reason: string, captureId?: string, seq?: number): void {
    const aboutCapture = captureId !== undefined;
    if (aboutCapture && captureId !== job.captureId) return;
    if (seq !== undefined) {
      job.memory.answered(seq);
      job.sent.delete(seq);
    }
    if (reason === "session_ended" || reason === "unknown_session") {
      if (job.ending !== null) this.jobs.shift();
      else this.restart(job);
    } else if (reason === "ahead_of_clock") {
      job.ahead += 1;
      if (job.ahead === AHEAD_LIMIT) this.stop(job);
    } else if (["before_start", "undecodable", "wrong_length", "too_large"].includes(reason)) {
      console.warn(`Stakeout refused a chunk: ${reason}`);
    } else if (reason === "bad_message") {
      console.warn("Stakeout couldn't read a message");
    } else if (job.ending !== null) {
      this.jobs.shift();
    } else {
      return this.fail(reason);
    }
    this.outstanding(job);
    this.advance();
  }

  private disconnect(): void {
    clearTimeout(this.renewal);
    clearInterval(this.watchdog);
    const socket = this.socket;
    if (!socket) return;
    this.socket = null;
    socket.onopen = socket.onmessage = socket.onclose = null;
    socket.close();
    this.waitingSince = null;
    if (this.ready) this.options.connected(false);
    this.ready = false;
    for (const job of this.jobs) {
      job.sent.clear();
      job.stopSent = false;
    }
  }

  private dropped(code: number): void {
    this.disconnect();
    if (code === 4003) return this.fail("disconnected");
    if (code === 4004) return this.fail("connected_again");
    const seconds = RETRY_SECONDS[Math.min(this.attempts, RETRY_SECONDS.length - 1)]!;
    this.attempts += 1;
    this.retry = setTimeout(() => {
      this.retry = undefined;
      this.advance();
    }, seconds * 1000);
  }

  private rest(): void {
    clearTimeout(this.retry);
    this.retry = undefined;
    this.attempts = 0;
    const wasBusy = this.socket !== null;
    this.disconnect();
    if (wasBusy) this.options.idle();
  }

  private fail(reason: string): void {
    const watching = this.jobs.some((job) => job.ending === null);
    this.jobs = [];
    this.rest();
    if (watching) this.options.stopped(reason);
  }
}
