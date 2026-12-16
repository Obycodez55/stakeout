import "server-only";

import { SignJWT } from "jose";

const USER_TTL_S = 10 * 60;
const SERVICE_TTL_S = 60;

function secret(): Uint8Array {
  const value = process.env.AUTH__JWT_SECRET;
  if (!value) throw new Error("AUTH__JWT_SECRET is not set");
  return new TextEncoder().encode(value);
}

async function mint(subject: string, audience: string, ttl: number) {
  const issued = Math.floor(Date.now() / 1000);
  const token = await new SignJWT()
    .setProtectedHeader({ alg: "HS256" })
    .setSubject(subject)
    .setAudience(audience)
    .setIssuedAt(issued)
    .setExpirationTime(issued + ttl)
    .sign(secret());
  return { token, expiresAt: new Date((issued + ttl) * 1000) };
}

export function mintUserToken(userId: string) {
  return mint(userId, "stakeout-api", USER_TTL_S);
}

export async function mintServiceToken() {
  return (await mint("web", "stakeout-internal", SERVICE_TTL_S)).token;
}
