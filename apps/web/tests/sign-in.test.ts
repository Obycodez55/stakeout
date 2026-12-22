// @vitest-environment node
import { Auth, setEnvDefaults, skipCSRFCheck, type AuthConfig } from "@auth/core";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { authConfig } from "../lib/auth-config";
import { fakeInternalApi } from "./internal-api";

const forwardedFor = vi.hoisted(() => ({ value: null as string | null }));
vi.mock("next/headers", () => ({
  headers: async () =>
    new Headers(forwardedFor.value ? { "x-forwarded-for": forwardedFor.value } : {}),
}));

const secret = "a-test-secret-of-at-least-32-bytes!!";
const origin = "http://localhost:3000";
const clientId = "google-client-id";

let api: ReturnType<typeof fakeInternalApi>;
let links: string[];
let googleProfile: { sub: string; email: string; email_verified: boolean };

const base64url = (value: object) => Buffer.from(JSON.stringify(value)).toString("base64url");

function google(url: URL, nonce: string | null) {
  if (url.pathname === "/.well-known/openid-configuration") {
    return Response.json({
      issuer: "https://accounts.google.com",
      authorization_endpoint: "https://accounts.google.com/authorize",
      token_endpoint: "https://accounts.google.com/token",
      userinfo_endpoint: "https://accounts.google.com/userinfo",
      jwks_uri: "https://accounts.google.com/jwks",
      id_token_signing_alg_values_supported: ["RS256"],
    });
  }
  const now = Math.floor(Date.now() / 1000);
  const claims = {
    iss: "https://accounts.google.com",
    aud: clientId,
    iat: now,
    exp: now + 60,
    ...(nonce && { nonce }),
    ...googleProfile,
  };
  return Response.json({
    access_token: "access",
    token_type: "bearer",
    id_token: `${base64url({ alg: "RS256" })}.${base64url(claims)}.c2ln`,
  });
}

let nonce: string | null;

beforeEach(() => {
  api = fakeInternalApi(secret);
  links = [];
  nonce = null;
  forwardedFor.value = null;
  vi.stubEnv("AUTH__JWT_SECRET", secret);
  vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test");
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    const url = new URL(request.url);
    if (url.host === "api.test") return api.handle(request);
    return google(url, nonce);
  });
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

function browser() {
  const config: AuthConfig = { ...authConfig(), basePath: "/api/auth", skipCSRFCheck };
  setEnvDefaults(
    {
      AUTH_SECRET: "another-test-secret-for-the-cookie",
      AUTH_TRUST_HOST: "true",
      AUTH_GOOGLE_ID: clientId,
      AUTH_GOOGLE_SECRET: "google-client-secret",
    },
    config,
  );
  for (const provider of config.providers) {
    const { id, options } = provider as { id: string; options?: Record<string, unknown> };
    if (id === "nodemailer") {
      options!.sendVerificationRequest = async ({ url }: { url: string }) => void links.push(url);
    }
  }
  const jar = new Map<string, string>();

  async function visit(path: string, body?: Record<string, string>) {
    const headers = new Headers({
      cookie: [...jar].map(([name, value]) => `${name}=${value}`).join("; "),
    });
    const response = await Auth(
      new Request(new URL(path, origin), {
        method: body ? "POST" : "GET",
        headers,
        body: body && new URLSearchParams(body),
      }),
      config,
    );
    for (const cookie of response.headers.getSetCookie()) {
      const [name, value] = cookie.split(";")[0].split(/=(.*)/);
      if (value) jar.set(name, value);
      else jar.delete(name);
    }
    return response;
  }

  return {
    visit,
    async userId() {
      const session = await (await visit("/api/auth/session")).json();
      return session?.user?.id as string | undefined;
    },
    async requestLink(email: string) {
      await visit("/api/auth/signin/nodemailer", { email, callbackUrl: origin });
      return links.at(-1)!;
    },
    async google(profile: typeof googleProfile) {
      googleProfile = profile;
      const started = await visit("/api/auth/signin/google", { callbackUrl: origin });
      const authorize = new URL(started.headers.get("Location")!);
      nonce = authorize.searchParams.get("nonce");
      const query = new URLSearchParams({ code: "code" });
      const state = authorize.searchParams.get("state");
      if (state) query.set("state", state);
      return visit(`/api/auth/callback/google?${query}`);
    },
  };
}

test("a magic link signs a new email in as a new, verified user", async () => {
  const visitor = browser();

  await visitor.visit(await visitor.requestLink("Ada@Example.com"));

  expect(api.users).toHaveLength(1);
  expect(api.users[0].email).toBe("ada@example.com");
  expect(api.users[0].email_verified_at).not.toBeNull();
  expect(await visitor.userId()).toBe(api.users[0].id);
});

test("a magic link lasts 15 minutes and works once", async () => {
  const first = browser();
  const link = await first.requestLink("ada@example.com");
  const lifetime = Date.parse(api.tokens[0].expires_at) - Date.now();
  expect(lifetime).toBeGreaterThan(14 * 60_000);
  expect(lifetime).toBeLessThanOrEqual(15 * 60_000);
  await first.visit(link);

  const second = browser();
  const response = await second.visit(link);

  expect(response.headers.get("Location")).toContain("/signin?error=Verification");
  expect(await second.userId()).toBeUndefined();
});

test("Google with the email of a magic-link user signs in as that user", async () => {
  const byLink = browser();
  await byLink.visit(await byLink.requestLink("ada@example.com"));

  const byGoogle = browser();
  await byGoogle.google({ sub: "g-1", email: "Ada@example.com", email_verified: true });

  expect(api.users).toHaveLength(1);
  expect(await byGoogle.userId()).toBe(await byLink.userId());
  expect(api.identities).toEqual([
    { user_id: api.users[0].id, provider: "google", provider_account_id: "g-1" },
  ]);
});

test("a magic link for the email of a Google user signs in as that user", async () => {
  const byGoogle = browser();
  await byGoogle.google({ sub: "g-1", email: "ada@example.com", email_verified: true });

  const byLink = browser();
  await byLink.visit(await byLink.requestLink("ada@example.com"));

  expect(api.users).toHaveLength(1);
  expect(await byLink.userId()).toBe(await byGoogle.userId());
});

test("Google is refused when the email isn't verified", async () => {
  const byLink = browser();
  await byLink.visit(await byLink.requestLink("ada@example.com"));

  const attacker = browser();
  const response = await attacker.google({
    sub: "g-2",
    email: "ada@example.com",
    email_verified: false,
  });

  expect(response.headers.get("Location")).toContain("/signin?error=AccessDenied");
  expect(await attacker.userId()).toBeUndefined();
  expect(api.identities).toEqual([]);
});

test("the session lasts 30 days", async () => {
  const visitor = browser();
  await visitor.visit(await visitor.requestLink("ada@example.com"));

  const { expires } = await (await visitor.visit("/api/auth/session")).json();

  const days = (Date.parse(expires) - Date.now()) / 86_400_000;
  expect(Math.round(days)).toBe(30);
});

test("asks whether a link may be sent, naming the address and the nearest proxy's caller", async () => {
  forwardedFor.value = "198.51.100.1, 203.0.113.7";

  await browser().requestLink("Ada@Example.com");

  expect(api.linkRequests).toEqual([{ email: "ada@example.com", client_ip: "203.0.113.7" }]);
});

test("sends no link past the limit, whether or not the address has an account", async () => {
  await browser().visit(await browser().requestLink("ada@example.com"));
  api.limit.reached = true;
  links = [];

  const refused = [];
  for (const email of ["ada@example.com", "nobody@example.com"]) {
    const response = await browser().visit("/api/auth/signin/nodemailer", {
      email,
      callbackUrl: origin,
    });
    refused.push(response.headers.get("Location"));
  }

  expect(links).toEqual([]);
  expect(refused).toEqual([
    `${origin}/signin?error=TooManyLinks`,
    `${origin}/signin?error=TooManyLinks`,
  ]);
});
