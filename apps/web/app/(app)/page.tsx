import Link from "next/link";

import { auth } from "@/auth";
import { AddStream } from "@/components/add-stream";
import { FollowsList } from "@/components/follows-list";
import { serverApi } from "@/lib/server-api";

export default async function Home() {
  const userId = (await auth())?.user?.id;
  if (!userId) return <Landing />;
  const { data } = await serverApi(userId).GET("/v1/follows");

  return (
    <div className="space-y-8">
      <AddStream />
      <section className="space-y-4">
        <h1 className="text-xl font-semibold">Your streams</h1>
        <FollowsList initial={data} />
      </section>
    </div>
  );
}

function Landing() {
  return (
    <section className="space-y-6 py-12">
      <h1 className="text-3xl font-semibold text-balance">Watches live streams for you</h1>
      <p className="text-muted-foreground">
        Paste a YouTube or Twitch link and say what you care about. Stakeout follows the stream,
        keeps a timeline of what happens and alerts you when your moment comes.
      </p>
      <Link
        href="/signin"
        className="inline-block rounded-md bg-primary px-4 py-2 font-medium text-primary-foreground"
      >
        Sign in
      </Link>
    </section>
  );
}
