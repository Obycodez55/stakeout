import type { components } from "@stakeout/api-client";

export type HypePoint = components["schemas"]["HypePointOut"];
export interface HypeSeries {
  bucket: number;
  items: HypePoint[];
}
export interface Peak {
  time: number;
  score: number;
}

const MAX_POINTS = 1000;
const PEAK_SCORE = 60;
const PEAK_SPACING = 120;

export const hypeKey = (streamId: string) => ["hype", streamId];

export const seriesEnd = (series: HypeSeries | undefined) => series?.items.at(-1)?.window_end ?? 0;

export function bucketFor(seconds: number): number {
  return Math.min(600, Math.max(10, Math.ceil(seconds / (10 * MAX_POINTS)) * 10));
}

export function foldPoint(series: HypeSeries, point: HypePoint): HypeSeries {
  const start = Math.floor(point.window_start / series.bucket) * series.bucket;
  const known = series.items.find((item) => item.window_start === start);
  if (known && known.score >= point.score) return series;
  const folded = { window_start: start, window_end: start + series.bucket, score: point.score };
  const others = series.items.filter((item) => item !== known);
  return {
    ...series,
    items: [...others, folded].sort((a, b) => a.window_start - b.window_start),
  };
}

export function mergeSeries(current: HypeSeries | undefined, fetched: HypeSeries): HypeSeries {
  // A bucket that straddles two of the new ones can't be folded into either.
  if (!current || fetched.bucket % current.bucket !== 0) return fetched;
  return current.items.reduce(foldPoint, fetched);
}

export function findPeaks(items: HypePoint[]): Peak[] {
  // A point the other side of a gap, such as a capture stall, isn't a neighbour.
  const beside = (item: HypePoint, other: HypePoint | undefined) =>
    other && (other.window_end === item.window_start || other.window_start === item.window_end)
      ? other.score
      : 0;
  const maxima = items
    .filter(
      (item, i) =>
        item.score >= PEAK_SCORE &&
        item.score >= beside(item, items[i - 1]) &&
        item.score >= beside(item, items[i + 1]),
    )
    .map((item) => ({ time: (item.window_start + item.window_end) / 2, score: item.score }))
    .sort((a, b) => b.score - a.score || a.time - b.time);
  const peaks: Peak[] = [];
  for (const peak of maxima) {
    if (peaks.every((other) => Math.abs(other.time - peak.time) >= PEAK_SPACING)) peaks.push(peak);
  }
  return peaks.sort((a, b) => a.time - b.time);
}
