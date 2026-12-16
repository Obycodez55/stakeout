import { render, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import Home from "../app/page";

vi.mock("@/auth", () => ({ auth: async () => null, signOut: vi.fn() }));

test("the signed-out home page names the app and offers sign-in", async () => {
  render(await Home());

  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Stakeout");
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/signin");
});
