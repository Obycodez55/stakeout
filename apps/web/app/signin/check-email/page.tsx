import type { Metadata } from "next";
import Link from "next/link";

export const metadata: Metadata = { title: "Check your inbox · Stakeout" };

export default function CheckEmail() {
  return (
    <main className="mx-auto max-w-sm space-y-4 p-6">
      <h1 className="text-2xl font-semibold">Check your inbox</h1>
      <p>We sent you a sign-in link. It works once and lasts 15 minutes.</p>
      <Link href="/signin" className="underline">
        Use a different email
      </Link>
    </main>
  );
}
