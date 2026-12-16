const PLATFORMS: Record<string, string> = { youtube: "YouTube", twitch: "Twitch", hls: "HLS" };

const STOPPED: Record<string, string> = {
  error: "Capture failed",
  capture_disabled: "Not capturing",
  offline: "Offline",
};

export function platformName(platform: string): string {
  return PLATFORMS[platform] ?? platform;
}

export function Status({ status }: { status: string }) {
  if (status === "live") {
    return (
      <span className="flex shrink-0 items-center gap-1.5 text-sm font-medium text-signal">
        <span aria-hidden className="size-2 rounded-full bg-signal" />
        Live
      </span>
    );
  }
  return (
    <span className="shrink-0 text-sm text-muted-foreground">{STOPPED[status] ?? "Ended"}</span>
  );
}
