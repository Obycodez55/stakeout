import type { Metadata } from "next";
import { redirect } from "next/navigation";
import type { ReactNode } from "react";

import { auth, signOut } from "@/auth";
import { ConnectedBrowsers } from "@/components/connected-browsers";
import { PushSwitch } from "@/components/push-settings";
import { SignOutButton } from "@/components/sign-out-button";
import { TelegramSettings } from "@/components/telegram-settings";
import { serverApi } from "@/lib/server-api";

export const metadata: Metadata = { title: "Settings · Stakeout" };

export default async function Settings() {
  const userId = (await auth())?.user?.id;
  if (!userId) redirect("/signin");
  const { data: me } = await serverApi(userId).GET("/v1/me");

  async function leave() {
    "use server";
    await signOut({ redirectTo: "/signin" });
  }

  return (
    <div className="space-y-6">
      <h1 className="text-xl font-semibold">Settings</h1>
      <Section title="Account">
        <p className="break-words">{me?.email}</p>
      </Section>
      <Section title="Push">
        <PushSwitch />
      </Section>
      <Section title="Telegram">
        <TelegramSettings initial={me} />
      </Section>
      <Section title="Browsers">
        <ConnectedBrowsers />
      </Section>
      <SignOutButton signOutAction={leave} />
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="space-y-2 rounded-lg border bg-card p-4">
      <h2 className="font-medium">{title}</h2>
      {children}
    </section>
  );
}
