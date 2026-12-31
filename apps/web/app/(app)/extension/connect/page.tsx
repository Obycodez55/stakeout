import type { Metadata } from "next";

import { auth } from "@/auth";
import { ConnectBrowser, SignInToConnect } from "@/components/connect-browser";
import { serverApi } from "@/lib/server-api";

export const metadata: Metadata = { title: "Connect this browser · Stakeout" };

export default async function Connect() {
  const userId = (await auth())?.user?.id;
  return (
    <div className="space-y-6">
      <h1 className="text-xl font-semibold">Connect this browser</h1>
      {userId ? (
        <ConnectBrowser email={(await serverApi(userId).GET("/v1/me")).data?.email ?? null} />
      ) : (
        <SignInToConnect />
      )}
    </div>
  );
}
