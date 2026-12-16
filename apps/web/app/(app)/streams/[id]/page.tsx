import { notFound, redirect } from "next/navigation";

import { auth } from "@/auth";
import { LiveTimeline } from "@/components/live-timeline";
import { serverApi } from "@/lib/server-api";

export default async function StreamPage({ params }: { params: Promise<{ id: string }> }) {
  const userId = (await auth())?.user?.id;
  if (!userId) redirect("/signin");
  const { id } = await params;
  const api = serverApi(userId);
  const [{ data: stream }, { data: timeline }] = await Promise.all([
    api.GET("/v1/streams/{id}", { params: { path: { id } } }),
    api.GET("/v1/streams/{id}/timeline", {
      params: { path: { id }, query: { order: "desc" } },
    }),
  ]);
  if (!stream) notFound();

  return (
    <LiveTimeline
      streamId={id}
      broadcastStartedAt={stream.broadcast_started_at}
      initial={timeline}
    />
  );
}
