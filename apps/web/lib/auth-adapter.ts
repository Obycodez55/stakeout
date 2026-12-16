import "server-only";

import { createClient } from "@stakeout/api-client";
import type { Adapter, AdapterUser } from "next-auth/adapters";

import { mintServiceToken } from "./api-token";
import { apiUrl } from "./api-url";

interface ApiUser {
  id: string;
  email: string | null;
  email_verified_at: string | null;
}

interface Result<T> {
  data?: T;
  response: Response;
}

function api() {
  return createClient(mintServiceToken, {
    baseUrl: apiUrl(),
    fetch: (request) => fetch(request),
  });
}

function expect<T>({ data, response }: Result<T>): T {
  if (data === undefined) throw new Error(`Accounts API refused (${response.status})`);
  return data;
}

function optional<T>(result: Result<T>): T | null {
  return result.response.status === 404 ? null : expect(result);
}

function toUser(user: ApiUser): AdapterUser {
  return {
    id: user.id,
    email: user.email!,
    emailVerified: user.email_verified_at ? new Date(user.email_verified_at) : null,
  };
}

const userOrNull = (result: Result<ApiUser>) => {
  const user = optional(result);
  return user && toUser(user);
};

export const adapter: Adapter = {
  async createUser({ email, emailVerified }) {
    const body = { email, email_verified_at: emailVerified?.toISOString() ?? null };
    return toUser(expect(await api().POST("/internal/auth/users", { body })));
  },
  async getUser(id) {
    const params = { path: { user_id: id } };
    return userOrNull(await api().GET("/internal/auth/users/{user_id}", { params }));
  },
  async getUserByEmail(email) {
    const params = { query: { email } };
    return userOrNull(await api().GET("/internal/auth/users", { params }));
  },
  async getUserByAccount({ provider, providerAccountId }) {
    const params = { query: { provider, provider_account_id: providerAccountId } };
    return userOrNull(await api().GET("/internal/auth/users", { params }));
  },
  async updateUser({ id, emailVerified }) {
    const params = { path: { user_id: id } };
    const result = emailVerified
      ? await api().PATCH("/internal/auth/users/{user_id}", {
          params,
          body: { email_verified_at: emailVerified.toISOString() },
        })
      : await api().GET("/internal/auth/users/{user_id}", { params });
    return toUser(expect(result));
  },
  async linkAccount({ userId, provider, providerAccountId }) {
    const body = { user_id: userId, provider, provider_account_id: providerAccountId };
    expect(await api().POST("/internal/auth/identities", { body }));
  },
  async createVerificationToken({ identifier, token, expires }) {
    const body = { identifier, token, expires_at: expires.toISOString() };
    expect(await api().POST("/internal/auth/verification-tokens", { body }));
    return { identifier, token, expires };
  },
  async useVerificationToken(body) {
    const used = optional(await api().POST("/internal/auth/verification-tokens/use", { body }));
    return used && { ...body, expires: new Date(used.expires_at) };
  },
};
