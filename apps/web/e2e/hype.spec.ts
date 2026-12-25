import { expect, test } from "@playwright/test";

import { freshEmail, signIn } from "./sign-in";
import { card, followStream, moment, seed } from "./stream";

test("the graph grows live, and a peak leads to its moments", async ({ page }) => {
  await signIn(page, freshEmail());
  await expect(page.getByRole("button", { name: "Account" })).toBeVisible();
  const streamId = await followStream(page);
  // More moments than a page holds, so the oldest have to be loaded to be shown.
  const seeded = Array.from({ length: 60 }, (_, i) => moment(`Seeded ${i}`, 100 + i * 200));
  seed("moments.py", streamId, seeded);
  seed(
    "hype.py",
    streamId,
    [
      { start: 0, score: 10 },
      { start: 100, score: 85 },
      { start: 5000, score: 75 },
      { start: 12000, score: 10 },
    ].map((point) => ({ ...point, publish: false })),
  );
  await page.setViewportSize({ width: 375, height: 700 });
  const connected = page.waitForResponse((r) => r.url().endsWith("/events"));
  const series = page.waitForResponse((r) => r.url().includes("/hype?bucket="));

  await page.goto(`/streams/${streamId}`);
  await connected;
  // 12,010 s of hype is more than 1,000 points at 10 s.
  expect((await series).url()).toContain("bucket=20");

  const graph = page.getByRole("region", { name: "Hype graph" });
  const peaks = graph.getByRole("button", { name: /^Peak at/ });
  await expect(peaks).toHaveCount(2);
  const triggers = page.getByRole("region", { name: "Triggers" });
  expect((await graph.boundingBox())!.y).toBeLessThan((await triggers.boundingBox())!.y);

  seed("hype.py", streamId, [{ start: 8000, score: 90, publish: true }]);
  await expect(peaks).toHaveCount(3, { timeout: 5000 });

  await expect(card(page, "Seeded 0")).toHaveCount(0);
  await graph.getByRole("button", { name: "Peak at 1:50, hype 85" }).click();
  await expect(card(page, "Seeded 0")).toBeInViewport();
  await expect(card(page, "Seeded 0")).toHaveAttribute("data-selected", "true");
  // The strip stays put above the card it led to.
  await expect(graph).toBeInViewport();
  const strip = (await graph.boundingBox())!;
  expect((await card(page, "Seeded 0").boundingBox())!.y).toBeGreaterThanOrEqual(
    strip.y + strip.height,
  );
  await expect(page.getByRole("article")).toHaveCount(60);

  // No moment is within a minute of this one.
  await graph.getByRole("button", { name: "Peak at 2:13:30, hype 90" }).click();
  await expect(graph.getByText("No moments here.")).toBeVisible();
  await expect(card(page, "Seeded 0")).not.toHaveAttribute("data-selected");
  await graph.getByRole("button", { name: /Show the nearest/ }).click();
  await expect(card(page, "Seeded 40")).toHaveAttribute("data-selected", "true");
  await expect(card(page, "Seeded 40")).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
});
