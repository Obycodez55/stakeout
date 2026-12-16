import type { components } from "@stakeout/api-client";

export type Item = components["schemas"]["TimelineItem"];

export const moment = (id: string, start: number, fields: Partial<Item> = {}): Item => ({
  id,
  kind: "statement",
  title: `Moment ${id}`,
  detail: "",
  stream_time_start: start,
  stream_time_end: start + 5,
  confidence: 0.8,
  evidence: [],
  deep_link: null,
  hype: null,
  my_rating: null,
  ...fields,
});
