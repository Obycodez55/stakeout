import Link from "next/link";

import { auth, signOut } from "@/auth";
import { ApiConnection } from "@/components/api-connection";
import { serverApi } from "@/lib/server-api";

export default async function Home() {
  const session = await auth();
  const userId = session?.user?.id;

  return (
    <main className="mx-auto max-w-2xl space-y-4 p-6">
      <h1 className="text-2xl font-semibold">Stakeout</h1>
      {userId ? <Account userId={userId} /> : <Link href="/signin">Sign in</Link>}
    </main>
  );
}

async function Account({ userId }: { userId: string }) {
  const { data } = await serverApi(userId).GET("/v1/me");

  async function leave() {
    "use server";
    await signOut({ redirectTo: "/signin" });
  }

  return (
    <>
      <p>{data ? `Signed in as ${data.email}` : "Can't load your account."}</p>
      <ApiConnection />
      <form action={leave}>
        <button className="underline">Sign out</button>
      </form>
    </>
  );
}
