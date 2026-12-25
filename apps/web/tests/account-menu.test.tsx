import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { AccountMenu } from "../components/account-menu";

afterEach(cleanup);

test("opens by keyboard, shows who is signed in and signs out", async () => {
  const signOut = vi.fn(async () => {});
  render(<AccountMenu email="ada@example.com" signOutAction={signOut} />);

  fireEvent.keyDown(screen.getByRole("button", { name: "Account" }), { key: "Enter" });

  expect((await screen.findByRole("menu")).textContent).toContain("ada@example.com");
  fireEvent.keyDown(screen.getByRole("menuitem", { name: "Sign out" }), { key: "Enter" });
  await waitFor(() => expect(signOut).toHaveBeenCalledOnce());
});

test("links to the settings", async () => {
  render(<AccountMenu email={null} signOutAction={async () => {}} />);

  fireEvent.keyDown(screen.getByRole("button", { name: "Account" }), { key: "Enter" });

  expect((await screen.findByRole("menuitem", { name: "Settings" })).getAttribute("href")).toBe(
    "/settings",
  );
});
