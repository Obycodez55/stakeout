import type { NextAuthConfig } from "next-auth";
import Google from "next-auth/providers/google";
import Nodemailer from "next-auth/providers/nodemailer";

import { adapter } from "./auth-adapter";

const DAY_S = 24 * 60 * 60;

export function authConfig() {
  return {
    adapter,
    providers: [
      // Safe only because the signIn callback refuses an unverified Google email.
      Google({ allowDangerousEmailAccountLinking: true }),
      Nodemailer({
        server: process.env.EMAIL__SMTP_URL || "smtp://localhost:1025",
        from: process.env.EMAIL__FROM || "Stakeout <signin@stakeout.localhost>",
        maxAge: 15 * 60,
      }),
    ],
    session: { strategy: "jwt", maxAge: 30 * DAY_S, updateAge: DAY_S },
    pages: { signIn: "/signin", verifyRequest: "/signin/check-email", error: "/signin" },
    callbacks: {
      signIn({ account, profile }) {
        return account?.provider !== "google" || profile?.email_verified === true;
      },
      session({ session, token }) {
        session.user.id = token.sub!;
        return session;
      },
    },
  } satisfies NextAuthConfig;
}
