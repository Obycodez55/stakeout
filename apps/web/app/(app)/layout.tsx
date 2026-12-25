import Link from "next/link";
import type { ReactNode } from "react";

import { auth, signOut } from "@/auth";
import { AccountMenu } from "@/components/account-menu";
import { Providers } from "@/components/providers";
import { serverApi } from "@/lib/server-api";

export default async function AppLayout({ children }: { children: ReactNode }) {
  const userId = (await auth())?.user?.id;

  return (
    <Providers>
      <header className="border-b pt-[env(safe-area-inset-top)]">
        <nav className="mx-auto flex h-14 max-w-2xl items-center justify-between px-4">
          <Link href="/" className="font-semibold">
            Stakeout
          </Link>
          {userId && <Account userId={userId} />}
        </nav>
      </header>
      <main className="mx-auto max-w-2xl p-4">{children}</main>
    </Providers>
  );
}

async function Account({ userId }: { userId: string }) {
  const { data } = await serverApi(userId).GET("/v1/me");

  async function leave() {
    "use server";
    await signOut({ redirectTo: "/signin" });
  }

  return <AccountMenu email={data?.email ?? null} signOutAction={leave} />;
}
