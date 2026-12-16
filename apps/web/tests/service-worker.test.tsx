import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { ServiceWorker } from "../components/service-worker";

afterEach(cleanup);

test("registers /sw.js once", () => {
  const register = vi.fn(async () => {});
  Object.defineProperty(navigator, "serviceWorker", { configurable: true, value: { register } });

  const view = render(<ServiceWorker />);
  view.rerender(<ServiceWorker />);

  expect(register.mock.calls).toEqual([["/sw.js"]]);
});
