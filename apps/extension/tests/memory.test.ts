import { beforeEach, expect, test } from "vitest";

import { CHUNK_SAMPLES, SoundMemory } from "../lib/memory";

let now: number;
let memory: SoundMemory;

beforeEach(() => {
  now = 0;
  memory = new SoundMemory(() => now);
  memory.report(true);
});

/** Plays `seconds` of sound as the worklet delivers it, with the tab's report each second. */
function play(seconds: number, usable = true) {
  for (let i = 0; i < seconds * 10; i++) {
    now += 100;
    memory.push(new Int16Array(1600).fill(1));
    if (now % 1000 === 0) memory.report(usable);
  }
}

const seqs = () => memory.unanswered().map((chunk) => chunk.seq);

test("cuts the sound into chunks of exactly five seconds", () => {
  play(12);

  expect(seqs()).toEqual([0, 1]);
  expect(memory.unanswered().map((chunk) => chunk.pcm.length)).toEqual([
    CHUNK_SAMPLES,
    CHUNK_SAMPLES,
  ]);
});

test("splits a delivery that crosses from one chunk into the next", () => {
  now = 10_000;
  memory.push(new Int16Array(CHUNK_SAMPLES * 2 - 1).fill(1));
  memory.push(new Int16Array(2).fill(2));
  memory.report(true);

  expect(seqs()).toEqual([0, 1]);
  expect(memory.unanswered()[1]!.pcm.at(-1)).toBe(2);
});

test("drops a chunk the tab was unusable in, and keeps counting", () => {
  play(6);
  play(2, false);
  play(9);

  expect(seqs()).toEqual([0, 2]);
});

test("holds a finished chunk until the tab is seen to be usable after it", () => {
  play(4);
  now += 1000;
  memory.push(new Int16Array(16_000));
  expect(seqs()).toEqual([]);

  memory.report(false);

  expect(seqs()).toEqual([]);
});

test("keeps the last 60 s only", () => {
  play(76);

  expect(seqs()).toEqual([3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]);
});

test("an answered chunk isn't sent again", () => {
  play(11);

  memory.answered(0);

  expect(seqs()).toEqual([1]);
});

test("skips the numbers of time in which no sound arrived, as when the computer slept", () => {
  play(7);
  now += 30_000;
  play(9);

  // sound resumes at 37 s, so the first whole chunk after it is the one from 40 s
  expect(seqs()).toEqual([0, 8]);
});

test("the last chunk of a capture is whatever was left", () => {
  play(7);

  memory.finish();

  expect(memory.unanswered().map((chunk) => [chunk.seq, chunk.pcm.length])).toEqual([
    [0, CHUNK_SAMPLES],
    [1, 32_000],
  ]);
});

test("a last chunk too short to matter, or from an unusable tab, is left out", () => {
  play(5);
  memory.push(new Int16Array(100));
  memory.finish();
  expect(seqs()).toEqual([0]);

  memory = new SoundMemory(() => now);
  memory.report(true);
  play(2);
  play(1, false);
  memory.finish();
  expect(seqs()).toEqual([]);
});
