export const SAMPLE_RATE = 16_000;
export const CHUNK_SAMPLES = 5 * SAMPLE_RATE;
const KEPT = 12; // 60 s
const MIN_LAST_SAMPLES = SAMPLE_RATE / 10;

export interface Chunk {
  seq: number;
  pcm: Int16Array;
  answered: boolean;
}

/** Cuts a capture's sound into chunks and keeps the last 60 s of them, in memory only. */
export class SoundMemory {
  private kept: Chunk[] = [];
  private current = new Int16Array(CHUNK_SAMPLES);
  private filled = 0;
  private seq = 0;
  private usable = false;
  private clean = false;
  /** A finished chunk waits for the tab's next report, which is a second behind the sound. */
  private held: Chunk[] = [];
  private started: number | null = null;

  constructor(private now: () => number) {}

  report(usable: boolean): void {
    if (usable) this.kept.push(...this.held);
    this.held = [];
    // a chunk not yet begun starts afresh
    this.clean = usable && (this.clean || this.filled === 0);
    this.usable = usable;
    this.forget();
  }

  push(samples: Int16Array): void {
    this.skipMissedTime(samples.length);
    let from = 0;
    while (from < samples.length) {
      const take = samples.subarray(from, from + CHUNK_SAMPLES - this.filled);
      this.current.set(take, this.filled);
      this.filled += take.length;
      from += take.length;
      if (this.filled === CHUNK_SAMPLES) this.close();
    }
  }

  /** Keeps what is left of the chunk being filled; no more sound comes. */
  finish(): void {
    if (this.usable) this.kept.push(...this.held);
    this.held = [];
    if (this.usable && this.clean && this.filled >= MIN_LAST_SAMPLES)
      this.kept.push({ seq: this.seq, pcm: this.current.slice(0, this.filled), answered: false });
    this.filled = 0;
    this.forget();
  }

  unanswered(): Chunk[] {
    return this.kept.filter((chunk) => !chunk.answered);
  }

  answered(seq: number): void {
    const chunk = this.kept.find((each) => each.seq === seq);
    if (chunk) chunk.answered = true;
  }

  private close(): void {
    if (this.clean) this.held.push({ seq: this.seq, pcm: this.current.slice(), answered: false });
    this.seq += 1;
    this.filled = 0;
    this.clean = this.usable;
  }

  // `seq` places the sound in time, so time with no sound has to use up numbers too.
  private skipMissedTime(arriving: number): void {
    const now = this.now();
    const counted = this.seq * CHUNK_SAMPLES + this.filled + arriving;
    this.started ??= now - (counted / SAMPLE_RATE) * 1000;
    const elapsed = ((now - this.started) / 1000) * SAMPLE_RATE;
    if (elapsed - counted <= CHUNK_SAMPLES) return;
    // the sound keeps its real place, and the chunk it lands in the middle of is dropped
    const position = Math.round(elapsed) - arriving;
    this.seq = Math.floor(position / CHUNK_SAMPLES);
    this.filled = position % CHUNK_SAMPLES;
    this.clean = this.usable && this.filled === 0;
  }

  private forget(): void {
    this.kept = this.kept.filter((chunk) => chunk.seq > this.seq - KEPT - 1);
  }
}
