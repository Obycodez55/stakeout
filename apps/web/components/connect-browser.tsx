"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect } from "react";

import { errorMessage, unwrap } from "@/lib/api-error";
import { api } from "@/lib/browser-api";
import { askExtension } from "@/lib/extension";

const NONCE = "extension-nonce";
const SIGN_IN = "/signin?next=/extension/connect";

/** Signing in drops the address's fragment, and its email link opens another tab. */
export function SignInToConnect() {
  useEffect(() => {
    const nonce = window.location.hash.slice(1);
    if (nonce) localStorage.setItem(NONCE, nonce);
    window.location.replace(SIGN_IN);
  }, []);

  return (
    <p className="text-muted-foreground">
      <Link href={SIGN_IN} className="underline">
        Sign in
      </Link>{" "}
      to connect this browser.
    </p>
  );
}

function browserName() {
  const platform = (navigator as { userAgentData?: { platform?: string } }).userAgentData?.platform;
  return platform ? `Chrome on ${platform}` : "Chrome";
}

export function ConnectBrowser({ email }: { email: string | null }) {
  const { data: page } = useQuery({
    queryKey: ["extension-check"],
    queryFn: async () => ({
      nonce: window.location.hash.slice(1) || localStorage.getItem(NONCE),
      installed: (await askExtension({ type: "ping" }))?.ok === true,
    }),
    staleTime: Infinity,
    gcTime: 0,
  });
  const connect = useMutation({
    mutationFn: async (nonce: string) => {
      const browser = await unwrap(
        api.POST("/v1/browsers", { body: { name: browserName() } }),
        "Couldn't connect. Try again.",
      );
      const answer = await askExtension({ type: "connect", nonce, key: browser.key });
      localStorage.removeItem(NONCE);
      if (answer?.ok) return;
      const { error, response } = await api.DELETE("/v1/browsers/{browser_id}", {
        params: { path: { browser_id: browser.id } },
      });
      if (!response.ok) throw new Error(errorMessage(error));
      throw new Error("This page is out of date. Click the Stakeout icon and click Connect again.");
    },
  });

  return (
    <div className="space-y-3 rounded-lg border bg-card p-4">
      <p className="break-words">
        Signed in as <span className="font-medium">{email}</span>
      </p>
      {!page ? (
        <p className="text-muted-foreground">Looking for the extension…</p>
      ) : !page.installed ? (
        <p role="alert" className="text-destructive">
          The Stakeout extension isn&apos;t installed in this browser. Add it to Chrome, then click
          its icon to connect.
        </p>
      ) : !page.nonce ? (
        <p role="alert" className="text-destructive">
          Start from the extension: click the Stakeout icon, then click Connect.
        </p>
      ) : connect.isSuccess ? (
        <p role="status">Connected. You can close this tab.</p>
      ) : (
        <>
          <button
            type="button"
            disabled={connect.isPending}
            onClick={() => connect.mutate(page.nonce!)}
            className="min-h-11 cursor-pointer rounded-md bg-primary px-4 font-medium text-primary-foreground disabled:opacity-50"
          >
            Connect this browser
          </button>
          {connect.error && (
            <p role="alert" className="text-sm text-destructive">
              {connect.error.message}
            </p>
          )}
        </>
      )}
    </div>
  );
}
