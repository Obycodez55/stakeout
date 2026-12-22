import type { Metadata } from "next";
import { redirect } from "next/navigation";
import { AuthError } from "next-auth";

import { auth, signIn } from "@/auth";

export const metadata: Metadata = { title: "Sign in · Stakeout" };

const ERRORS: Record<string, string> = {
  Verification: "That sign-in link has expired or was already used. Ask for a new one.",
  TooManyLinks: "Too many sign-in links were asked for. Wait 15 minutes and try again.",
  AccessDenied: "Google hasn't verified that email address. Sign in with an email link instead.",
};

async function start(provider: "google" | "nodemailer", formData?: FormData) {
  try {
    await signIn(provider, { redirectTo: "/", email: formData?.get("email")?.toString() ?? "" });
  } catch (error) {
    if (error instanceof AuthError) redirect(`/signin?error=${error.type}`);
    throw error;
  }
}

export default async function SignIn({
  searchParams,
}: {
  searchParams: Promise<{ error?: string }>;
}) {
  // Signing in again while signed in would link the new Google account to the current user.
  if ((await auth())?.user) redirect("/");
  const { error } = await searchParams;

  async function google() {
    "use server";
    await start("google");
  }

  async function emailLink(formData: FormData) {
    "use server";
    await start("nodemailer", formData);
  }

  const button = "w-full rounded-md px-4 py-2 font-medium";

  return (
    <main className="mx-auto max-w-sm space-y-6 p-6">
      <h1 className="text-2xl font-semibold">Sign in to Stakeout</h1>
      {error && (
        <p role="alert" className="text-destructive">
          {ERRORS[error] ?? "Sign-in failed. Try again."}
        </p>
      )}
      <form action={google}>
        <button className={`${button} border`}>Continue with Google</button>
      </form>
      <form action={emailLink} className="space-y-3">
        <label className="block space-y-1">
          <span>Email</span>
          <input
            type="email"
            name="email"
            autoComplete="email"
            required
            className="w-full rounded-md border border-input bg-transparent px-3 py-2"
          />
        </label>
        <button className={`${button} bg-primary text-primary-foreground`}>Email me a link</button>
      </form>
    </main>
  );
}
