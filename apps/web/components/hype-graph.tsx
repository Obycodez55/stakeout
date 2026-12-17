"use client";

import "uplot/dist/uPlot.min.css";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useEffectEvent, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import uPlot from "uplot";

import { api } from "@/lib/browser-api";
import {
  bucketFor,
  findPeaks,
  hypeKey,
  mergeSeries,
  seriesEnd,
  type HypePoint,
  type HypeSeries,
} from "@/lib/hype";
import { SELECTION_REACH } from "@/lib/moment-jump";
import { formatStreamTime } from "@/lib/timeline";

// Round minutes and hours, not uPlot's decimal steps.
const AXIS_STEPS = [10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];

interface Props {
  streamId: string;
  /** Where the stream's hype ended when the page was rendered. */
  streamEnd: number | null;
  initial?: HypeSeries;
  selected: number | null;
  onSelect: (time: number) => void;
  children?: ReactNode;
}

export function HypeGraph({ streamId, streamEnd, initial, selected, onSelect, children }: Props) {
  const client = useQueryClient();
  const read = () => client.getQueryData<HypeSeries>(hypeKey(streamId));
  const { data, refetch } = useQuery({
    queryKey: hypeKey(streamId),
    queryFn: async () => {
      const bucket = bucketFor(Math.max(streamEnd ?? 0, seriesEnd(read())));
      const { data, response } = await api.GET("/v1/streams/{id}/hype", {
        params: { path: { id: streamId }, query: { bucket } },
      });
      if (!data) throw new Error(`Couldn't load the hype graph (${response.status})`);
      return mergeSeries(read(), { bucket, items: data.items });
    },
    initialData: initial,
    // Live events keep it current, and reconnecting reloads it.
    staleTime: Infinity,
  });

  const outgrown = data !== undefined && bucketFor(seriesEnd(data)) > data.bucket;
  useEffect(() => {
    if (outgrown) void refetch();
  }, [outgrown, refetch]);

  if (!data?.items.length) return null;
  return (
    <section
      aria-label="Hype graph"
      className="sticky top-[env(safe-area-inset-top)] z-[5] mb-3 space-y-2 bg-background py-2 sm:static"
    >
      <HypeChart items={data.items} selected={selected} onSelect={onSelect} />
      {children}
    </section>
  );
}

interface ChartProps {
  items: HypePoint[];
  selected: number | null;
  onSelect: (time: number) => void;
}

function HypeChart({ items, selected, onSelect }: ChartProps) {
  const container = useRef<HTMLDivElement>(null);
  const plot = useRef<uPlot | null>(null);
  const [over, setOver] = useState<HTMLElement | null>(null);
  const start = items[0].window_start;
  const end = items.at(-1)!.window_end;
  const across = (time: number) => `${((time - start) / (end - start)) * 100}%`;

  const tap = useEffectEvent((fraction: number) => onSelect(start + fraction * (end - start)));
  const bounds = useRef<[number, number]>([start, end]);

  useEffect(() => {
    const element = container.current!;
    const colour = (name: string) => () => getComputedStyle(element).getPropertyValue(name);
    const chart = new uPlot(
      {
        width: element.clientWidth,
        height: element.clientHeight,
        padding: [12, 28, 0, 16],
        legend: { show: false },
        cursor: { y: false, points: { show: false }, drag: { x: false, y: false } },
        scales: { x: { time: false, range: () => bounds.current }, y: { range: [0, 100] } },
        axes: [
          {
            stroke: colour("--muted-foreground"),
            grid: { show: false },
            ticks: { show: false },
            size: 24,
            space: 80,
            incrs: AXIS_STEPS,
            values: (_, ticks) => ticks.map(formatStreamTime),
          },
          { show: false },
        ],
        series: [{}, { stroke: colour("--signal"), width: 1.5, points: { show: false } }],
      },
      [[], []],
      element,
    );
    plot.current = chart;
    chart.over.addEventListener("click", (event) => {
      const box = chart.over.getBoundingClientRect();
      tap((event.clientX - box.left) / box.width);
    });
    setOver(chart.over);

    const resized = new ResizeObserver(() =>
      chart.setSize({ width: element.clientWidth, height: element.clientHeight }),
    );
    resized.observe(element);
    const theme = window.matchMedia("(prefers-color-scheme: light)");
    const recolour = () => chart.redraw();
    theme.addEventListener("change", recolour);
    return () => {
      theme.removeEventListener("change", recolour);
      resized.disconnect();
      chart.destroy();
      plot.current = null;
    };
  }, []);

  useEffect(() => {
    bounds.current = [start, end];
    plot.current?.setData([
      items.map((item) => (item.window_start + item.window_end) / 2),
      items.map((item) => item.score),
    ]);
  }, [items, start, end]);

  return (
    <div ref={container} className="h-28 w-full cursor-pointer sm:h-40">
      {over &&
        createPortal(
          <>
            {selected !== null && (
              <div
                className="pointer-events-none absolute inset-y-0 bg-signal/15"
                style={{
                  left: across(Math.max(start, selected - SELECTION_REACH)),
                  right: `calc(100% - ${across(Math.min(end, selected + SELECTION_REACH))})`,
                }}
              />
            )}
            {findPeaks(items).map((peak) => (
              <button
                key={peak.time}
                type="button"
                aria-label={`Peak at ${formatStreamTime(peak.time)}, hype ${peak.score}`}
                onClick={(event) => {
                  event.stopPropagation();
                  onSelect(peak.time);
                }}
                className="group absolute flex size-6 -translate-1/2 cursor-pointer items-center justify-center rounded-full"
                style={{ left: across(peak.time), top: `${100 - peak.score}%` }}
              >
                <span className="size-2 rounded-full bg-signal group-hover:size-3" />
              </button>
            ))}
          </>,
          over,
        )}
    </div>
  );
}
