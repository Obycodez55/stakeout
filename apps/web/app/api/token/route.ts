import { auth } from "@/auth";
import { mintUserToken } from "@/lib/api-token";

// Wrapping the handler, rather than calling auth() inside it, is what renews the session cookie.
export const GET = auth(async (request) => {
  const headers = { "Cache-Control": "no-store" };
  const userId = request.auth?.user?.id;
  if (!userId) {
    const error = { code: "UNAUTHENTICATED", message: "Sign in to continue." };
    return Response.json({ error }, { status: 401, headers });
  }
  const { token, expiresAt } = await mintUserToken(userId);
  return Response.json({ token, expires_at: expiresAt.toISOString() }, { headers });
});
