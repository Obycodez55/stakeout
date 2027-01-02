import type { Problem as TabProblem, TabState } from "./sites";

/** `moved` is a tab that no longer shows the stream being captured. */
export type Problem = TabProblem | "checking" | "moved";

export type Status =
  { phase: "starting" | "watching" | "reconnecting" } | { phase: "unusable"; problem: Problem };

const SILENT_TAB_MS = 3000;
const PATIENCE_MS = 60_000;
// The problems a person has to come back for, unlike an ad or a mute.
const ENDING: Problem[] = ["paused", "moved", "not_live"];

/** Decides, from what the tab and the connection report, whether this browser is watching. */
export class Rules {
  private problem: Problem | null = "checking";
  private since: number;
  private heard: number;
  private offlineSince: number | null;
  private toldOffline = false;
  private onTimeline = false;
  private online = false;
  private everOnline = false;

  constructor(
    private url: string,
    private now: () => number,
  ) {
    this.since = this.heard = now();
    this.offlineSince = now();
  }

  get usable(): boolean {
    return this.problem === null;
  }

  report(state: TabState): void {
    this.heard = this.now();
    const stream = state.status === "none" ? undefined : state.stream;
    if (stream?.url !== this.url) this.become("moved");
    else if (state.status === "unusable") this.become(state.problem);
    else this.become(state.status === "checking" ? "checking" : null);
  }

  connected(connected: boolean): void {
    this.online = connected;
    this.onTimeline = false;
    this.everOnline ||= connected;
    this.offlineSince = connected ? null : this.now();
    if (connected) this.toldOffline = false;
  }

  /** A chunk is on the timeline. */
  acked(): void {
    this.onTimeline = true;
  }

  tick(): { end?: Problem; notify?: "offline" } {
    const now = this.now();
    if (now - this.heard > SILENT_TAB_MS) this.become("moved");
    if (this.problem && ENDING.includes(this.problem) && now - this.since >= PATIENCE_MS)
      return { end: this.problem };
    if (!this.toldOffline && this.offlineSince !== null && now - this.offlineSince > PATIENCE_MS) {
      this.toldOffline = true;
      return { notify: "offline" };
    }
    return {};
  }

  status(): Status {
    if (this.problem && this.problem !== "checking")
      return { phase: "unusable", problem: this.problem };
    if (!this.online && this.everOnline) return { phase: "reconnecting" };
    return { phase: this.onTimeline && !this.problem ? "watching" : "starting" };
  }

  private become(problem: Problem | null): void {
    if (problem === this.problem) return;
    this.problem = problem;
    this.since = this.now();
    if (problem) this.onTimeline = false;
  }
}
