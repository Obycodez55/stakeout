import { jwtVerify } from "jose";

interface FakeUser {
  id: string;
  email: string;
  email_verified_at: string | null;
}

interface FakeToken {
  identifier: string;
  token: string;
  expires_at: string;
}

export function fakeInternalApi(secret: string) {
  const users: FakeUser[] = [];
  const identities: { user_id: string; provider: string; provider_account_id: string }[] = [];
  const tokens: FakeToken[] = [];

  const linkRequests: { email: string; client_ip: string | null }[] = [];
  const limit = { reached: false };

  const notFound = () => Response.json({ error: { code: "NOT_FOUND" } }, { status: 404 });

  async function handle(request: Request): Promise<Response> {
    const bearer = request.headers.get("Authorization")?.replace("Bearer ", "") ?? "";
    try {
      await jwtVerify(bearer, new TextEncoder().encode(secret), { audience: "stakeout-internal" });
    } catch {
      return new Response(null, { status: 401 });
    }
    const url = new URL(request.url);
    const path = url.pathname.replace("/internal/auth", "");
    const body = request.method === "GET" ? null : await request.json();
    const found = (user?: FakeUser) => (user ? Response.json(user) : notFound());

    if (path === "/users" && request.method === "POST") {
      let user = users.find((u) => u.email === body.email);
      if (!user) {
        user = {
          id: crypto.randomUUID(),
          email: body.email,
          email_verified_at: body.email_verified_at ?? null,
        };
        users.push(user);
      }
      return Response.json(user, { status: 201 });
    }
    if (path === "/users") {
      const email = url.searchParams.get("email");
      if (email) return found(users.find((u) => u.email === email));
      const identity = identities.find(
        (i) =>
          i.provider === url.searchParams.get("provider") &&
          i.provider_account_id === url.searchParams.get("provider_account_id"),
      );
      return found(users.find((u) => u.id === identity?.user_id));
    }
    if (path.startsWith("/users/")) {
      const user = users.find((u) => u.id === path.slice("/users/".length));
      if (user && request.method === "PATCH") user.email_verified_at = body.email_verified_at;
      return found(user);
    }
    if (path === "/identities") {
      identities.push(body);
      return Response.json(body, { status: 201 });
    }
    if (path === "/magic-links") {
      linkRequests.push(body);
      return new Response(null, { status: limit.reached ? 429 : 204 });
    }
    if (path === "/verification-tokens") {
      tokens.push(body);
      return Response.json(body, { status: 201 });
    }
    if (path === "/verification-tokens/use") {
      const index = tokens.findIndex(
        (t) => t.identifier === body.identifier && t.token === body.token,
      );
      return index < 0 ? notFound() : Response.json(tokens.splice(index, 1)[0]);
    }
    return notFound();
  }

  return { handle, users, identities, tokens, linkRequests, limit };
}
