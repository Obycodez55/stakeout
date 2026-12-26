import { notFound, redirect } from "next/navigation";

import { auth } from "@/auth";
import { LiveTimeline } from "@/components/live-timeline";
import { PushOffer } from "@/components/push-settings";
import { StreamHeader } from "@/components/stream-header";
import { StreamSettings } from "@/components/stream-settings";
import { TriggersPanel } from "@/components/triggers-panel";
import { YourAlerts } from "@/components/your-alerts";
import { bucketFor } from "@/lib/hype";
import { serverApi } from "@/lib/server-api";

export default async function StreamPage({ params }: PageProps<"/streams/[id]">) {
  const userId = (await auth())?.user?.id;
  if (!userId) redirect("/signin");
  const { id } = await params;
  const api = serverApi(userId);
  const streamRequest = api.GET("/v1/streams/{id}", { params: { path: { id } } });
  // How long the stream's hype is decides how coarsely to ask for it.
  const hypeRequest = streamRequest.then(async ({ data }) => {
    if (!data) return undefined;
    const bucket = bucketFor(data.hype_end ?? 0);
    const hype = await api.GET("/v1/streams/{id}/hype", {
      params: { path: { id }, query: { bucket } },
    });
    return hype.data && { bucket, items: hype.data.items };
  });
  const [
    { data: stream, response },
    { data: follows },
    { data: timeline },
    { data: alerts },
    hype,
  ] = await Promise.all([
    streamRequest,
    api.GET("/v1/follows"),
    api.GET("/v1/streams/{id}/timeline", {
      params: { path: { id }, query: { order: "desc" } },
    }),
    api.GET("/v1/alerts", { params: { query: { stream_id: id } } }),
    hypeRequest,
  ]);
  // A malformed id is refused as invalid rather than missing.
  if (response.status === 404 || response.status === 422) notFound();
  if (!stream || !follows) throw new Error(`Couldn't load the stream (${response.status})`);

  return (
    <div className="space-y-6">
      <StreamHeader
        key={stream.id}
        stream={stream}
        followed={follows.items.some((follow) => follow.stream.id === stream.id)}
      />
      <StreamSettings streamId={stream.id} follows={follows} />
      <PushOffer streamId={stream.id} />
      <LiveTimeline
        streamId={stream.id}
        broadcastStartedAt={stream.broadcast_started_at}
        initial={timeline}
        initialHype={hype}
        hypeEnd={stream.hype_end}
      >
        <TriggersPanel streamId={stream.id} follows={follows} />
        <YourAlerts
          streamId={stream.id}
          broadcastStartedAt={stream.broadcast_started_at}
          initial={alerts}
        />
      </LiveTimeline>
    </div>
  );
}
