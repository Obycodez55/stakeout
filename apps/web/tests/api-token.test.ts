// @vitest-environment node
import { jwtVerify } from "jose";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { mintServiceToken, mintUserToken } from "../lib/api-token";

const secret = "a-test-secret-of-at-least-32-bytes!!";
const key = new TextEncoder().encode(secret);

beforeEach(() => {
  vi.stubEnv("AUTH__JWT_SECRET", secret);
});
afterEach(() => {
  vi.unstubAllEnvs();
});

test("a user token is for the API, carries the user id and lasts 10 minutes", async () => {
  const { token, expiresAt } = await mintUserToken("0190f1d2-user");

  const { payload, protectedHeader } = await jwtVerify(token, key, { audience: "stakeout-api" });

  expect(protectedHeader.alg).toBe("HS256");
  expect(payload.sub).toBe("0190f1d2-user");
  expect(payload.exp! - payload.iat!).toBe(600);
  expect(expiresAt.getTime()).toBe(payload.exp! * 1000);
});

test("a service token is for the internal routes only and lasts 60 seconds", async () => {
  const token = await mintServiceToken();

  const { payload } = await jwtVerify(token, key, { audience: "stakeout-internal" });

  expect(payload.sub).toBe("web");
  expect(payload.exp! - payload.iat!).toBe(60);
});

test("minting without a secret names the missing variable", async () => {
  vi.stubEnv("AUTH__JWT_SECRET", "");

  await expect(mintUserToken("u")).rejects.toThrow("AUTH__JWT_SECRET");
});
