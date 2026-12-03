import { type Page, expect, test } from "@playwright/test";

import { answer, mockChat } from "./chat-mock";

// Site analytics (4.9), with the stand-in for Umami's script (tests/mock-api.mjs), which
// records in window.counted what Umami's would send.

const counted = (page: Page) =>
  page.evaluate(() => (window as unknown as { counted?: string[] }).counted ?? []);

test("the public pages are counted, through the app's own address", async ({ page }) => {
  const script = page.waitForRequest("**/stats/script.js");
  await page.goto("/");

  await script;
  await expect.poll(() => counted(page)).toEqual(["/"]);

  await page.goto("/try?utm_source=test-link");
  await expect.poll(() => counted(page)).toEqual(["/try"]);
  await expect(page.getByText("Visits to these pages are counted, without cookies")).toBeVisible();
  expect(await page.context().cookies()).toEqual([]);
});

test("the storefront counts the chat opened and messages sent, not what they say", async ({
  page,
}) => {
  await mockChat(page, { replies: [answer("Happy to help.")] });
  await page.goto("/demo/outdoor");
  await expect.poll(() => counted(page)).toEqual(["/demo/outdoor"]);

  await page.getByRole("button", { name: "Open chat" }).click();
  const widget = page.frameLocator("iframe.solvestar-frame");
  await expect(widget.getByRole("heading", { name: "Eastwind Outdoor" })).toBeVisible();
  await widget.getByRole("textbox", { name: "Message" }).fill("Where is my order?");
  await widget.getByRole("textbox", { name: "Message" }).press("Enter");
  await expect(widget.locator('[data-role="assistant"][data-final="true"]')).toContainText(
    "Happy to help.",
  );

  await expect
    .poll(() => counted(page))
    .toEqual(["/demo/outdoor", "chat opened", "message sent"]);
});

test("the console, sign-in, and the widget's own page are not counted", async ({ page }) => {
  await page.goto("/");
  await expect.poll(() => counted(page)).toEqual(["/"]);

  // After moving on within the app, the filter drops what Umami's script would send.
  const kept = await page.evaluate(() => {
    const filter = (window as unknown as { solvestarAnalyticsFilter: (t: string, p: object) => object | null })
      .solvestarAnalyticsFilter;
    return ["/console", "/console/eastwind-outdoor", "/auth/login", "/widget?key=k", "/try", "/demo/home"]
      .filter((path) => filter("event", { url: `http://localhost:3100${path}` }) !== null);
  });
  expect(kept).toEqual(["/try", "/demo/home"]);

  // The console's pages don't load it at all.
  await page.goto("/console");
  await page.fill("#username", "olivia");
  await page.click("#kc-login");
  await expect(page).toHaveURL("/console");
  await expect(page.locator('script[src="/analytics.js"]')).toHaveCount(0);
});

test("/stats passes on Umami's script and reports, nothing else", async ({ request }) => {
  expect((await request.get("/stats/script.js")).status()).toBe(200);
  expect((await request.post("/stats/api/auth/login", { data: {} })).status()).toBe(404);
  expect((await request.get("/stats/api/websites")).status()).toBe(404);
  expect((await request.get("/stats/api/send")).status()).toBe(404);
});
