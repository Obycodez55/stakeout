import { expect, test, vi } from "vitest";

import SignIn from "../app/signin/page";

vi.mock("@/auth", () => ({ auth: async () => ({ user: { id: "user-1" } }), signIn: vi.fn() }));
vi.mock("next-auth", () => ({ AuthError: class extends Error {} }));
vi.mock("next/navigation", () => ({
  redirect: (to: string) => {
    throw new Error(`redirect ${to}`);
  },
}));

test.each([
  ["/extension/connect", "/extension/connect"],
  ["https://evil.example", "/"],
  ["//evil.example", "/"],
  [undefined, "/"],
])("signed in with next=%s it goes to %s", async (next, to) => {
  await expect(SignIn({ searchParams: Promise.resolve({ next }) })).rejects.toThrow(
    new Error(`redirect ${to}`),
  );
});
