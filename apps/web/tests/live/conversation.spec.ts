// One real conversation per brand, in the demo storefront, against the running stack: the
// api, the gateway, and the Eastwind API, with both knowledge bases ingested. Calls the real
// models (a few cents) and records the conversations in the SolveStar database.

import { expect, test } from "@playwright/test";

const QUESTIONS = [
  { store: "outdoor", brand: "Eastwind Outdoor", question: "Can I return a tent I used once?" },
  { store: "home", brand: "Eastwind Home", question: "What size rug should go under a queen bed?" },
];

for (const { store, brand, question } of QUESTIONS) {
  test(`${brand}: a help-center question gets a cited answer`, async ({ page }) => {
    await page.goto(`/demo/${store}`);
    await page.getByRole("button", { name: "Open chat" }).click();
    const widget = page.frameLocator("iframe.solvestar-frame");
    await expect(widget.getByRole("heading", { name: brand })).toBeVisible();

    await widget.getByRole("textbox", { name: "Message" }).fill(question);
    await widget.getByRole("button", { name: "Send" }).click();

    const reply = widget.locator('[data-role="assistant"][data-final="true"]');
    await expect(reply).toBeVisible({ timeout: 90_000 });
    await expect(reply.getByText("Sources")).toBeVisible();
    const source = reply.locator("li a").first();
    await expect(source).toHaveAttribute("href", /^https:\/\/help\.eastwind-/);
    console.log(`${brand}: ${(await reply.locator("> div").first().innerText()).slice(0, 300)}`);
  });
}
