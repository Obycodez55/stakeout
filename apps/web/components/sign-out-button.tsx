"use client";

import { useTransition } from "react";

import { signOutHere } from "@/lib/push";

export function SignOutButton({ signOutAction }: { signOutAction: () => Promise<void> }) {
  const [pending, start] = useTransition();
  return (
    <button
      type="button"
      disabled={pending}
      onClick={() => start(() => signOutHere(signOutAction))}
      className="min-h-11 cursor-pointer rounded-md border px-4 disabled:opacity-50"
    >
      Sign out
    </button>
  );
}
