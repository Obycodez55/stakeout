import { expect, test } from "@playwright/test";

import { freshEmail, signIn } from "./sign-in";
import { followStream, seed } from "./stream";

test("a quiet alert is listed on the stream page as sent quietly", async ({ page }) => {
  test.setTimeout(90_000);
  await signIn(page, freshEmail());
  const streamId = await followStream(page);
  await page.goto(`/streams/${streamId}`);
  const alerts = page.getByRole("region", { name: "Your alerts" });
  await expect(alerts).toContainText("No alerts yet.");

  seed("alerts.py", streamId, [
    { title: "The price is out", quote: "it's 499", start: 65, quiet: true },
  ]);
  // It reads again on its own every 30 seconds.
  await expect(alerts.getByRole("listitem")).toContainText("The price is out", { timeout: 40_000 });
  await expect(alerts.getByRole("listitem")).toContainText("sent quietly");

  await page.reload();
  await expect(alerts.getByRole("listitem")).toContainText("it's 499");
});
