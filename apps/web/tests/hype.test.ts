import { expect, test } from "vitest";

import { bucketFor, findPeaks, foldPoint, mergeSeries } from "../lib/hype";

const point = (start: number, score: number, width = 10) => ({
  window_start: start,
  window_end: start + width,
  score,
});

test("the bucket is the smallest that keeps the whole stream under about 1,000 points", () => {
  expect(bucketFor(0)).toBe(10);
  expect(bucketFor(10_000)).toBe(10);
  expect(bucketFor(10_010)).toBe(20);
  expect(bucketFor(12 * 3600)).toBe(50);
  expect(bucketFor(1000 * 3600)).toBe(600);
});

test("a live point raises its bucket or starts the next one", () => {
  const series = { bucket: 30, items: [point(0, 40, 30)] };

  expect(foldPoint(series, point(10, 70)).items).toEqual([point(0, 70, 30)]);
  expect(foldPoint(series, point(20, 10)).items).toEqual([point(0, 40, 30)]);
  expect(foldPoint(series, point(40, 55)).items).toEqual([point(0, 40, 30), point(30, 55, 30)]);
});

test("a point that arrives late takes its place in stream time", () => {
  const series = { bucket: 10, items: [point(0, 1), point(20, 3)] };

  expect(foldPoint(series, point(10, 2)).items.map((p) => p.score)).toEqual([1, 2, 3]);
});

test("a fetched series keeps what arrived while it was loading", () => {
  const current = { bucket: 10, items: [point(0, 90), point(10, 20)] };
  const fetched = { bucket: 20, items: [point(0, 50, 20)] };

  expect(mergeSeries(current, fetched).items).toEqual([point(0, 90, 20)]);
  expect(mergeSeries(undefined, fetched)).toBe(fetched);
  // 20 s buckets straddle 30 s ones, so their maxima can't be moved across.
  const coarser = { bucket: 30, items: [point(0, 5, 30)] };
  expect(mergeSeries({ bucket: 20, items: [point(20, 99, 20)] }, coarser)).toBe(coarser);
});

test("peaks are local maxima of 60 or more, at least two minutes apart", () => {
  const scores = [10, 59, 10, 80, 10, 70, 10];
  const near = scores.map((score, i) => point(i * 10, score));
  const far = [...near, point(300, 60), point(310, 30)];

  expect(findPeaks(far)).toEqual([
    { time: 35, score: 80 },
    { time: 305, score: 60 },
  ]);
});

test("a climb isn't a peak until it turns", () => {
  expect(findPeaks([point(0, 70), point(10, 80), point(20, 90)])).toEqual([
    { time: 25, score: 90 },
  ]);
});

test("points the other side of a gap don't hide a peak", () => {
  expect(findPeaks([point(0, 90), point(5000, 75)]).map((p) => p.score)).toEqual([90, 75]);
});
