import { expect, test as setup } from "@playwright/test";

import { mockChat } from "../mocked/chat-mock";

// Before the mocked tests: open the widget once, so the dev server compiles it here and not
// in whichever test opens it first (on a busy machine, longer than that test's 5 seconds).
setup("the widget, compiled", async ({ page }) => {
  await mockChat(page);
  await page.goto("/demo/outdoor");
  await page.getByRole("button", { name: "Open chat" }).click();
  const widget = page.frameLocator("iframe.solvestar-frame");
  await expect(widget.getByRole("heading", { name: "Eastwind Outdoor" })).toBeVisible({
    timeout: 60_000,
  });
});
