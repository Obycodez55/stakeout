import { notFound, redirect } from "next/navigation";

import { auth } from "@/auth";
import { LiveTimeline } from "@/components/live-timeline";
import { PushOffer } from "@/components/push-settings";
import { StreamHeader } from "@/components/stream-header";
import { StreamSettings } from "@/components/stream-settings";
import { TriggersPanel } from "@/components/triggers-panel";
import { serverApi } from "@/lib/server-api";

export default async function StreamPage({ params }: PageProps<"/streams/[id]">) {
  const userId = (await auth())?.user?.id;
  if (!userId) redirect("/signin");
  const { id } = await params;
  const api = serverApi(userId);
  const [{ data: stream, response }, { data: follows }, { data: timeline }] = await Promise.all([
    api.GET("/v1/streams/{id}", { params: { path: { id } } }),
    api.GET("/v1/follows"),
    api.GET("/v1/streams/{id}/timeline", {
      params: { path: { id }, query: { order: "desc" } },
    }),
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
      <StreamSettings streamId={stream.id} />
      <PushOffer streamId={stream.id} />
      <TriggersPanel streamId={stream.id} />
      <LiveTimeline
        streamId={stream.id}
        broadcastStartedAt={stream.broadcast_started_at}
        initial={timeline}
      />
    </div>
  );
}
