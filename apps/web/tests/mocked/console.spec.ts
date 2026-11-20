import { type Page, expect, test } from "@playwright/test";

// The console against the stand-in identity provider and api (tests/mock-api.mjs).

async function signIn(page: Page, user: string, path = "/console") {
  await page.goto(path);
  await page.fill("#username", user);
  await page.click("#kc-login");
}

test("asks to sign in, then shows the user and their stores", async ({ page }) => {
  await signIn(page, "olivia");

  await expect(page).toHaveURL("/console");
  await expect(page.locator('[data-slot="user"]')).toHaveText("Olivia Park (agent)");
  await expect(page.getByRole("link", { name: /Eastwind Outdoor/ })).toBeVisible();
  await expect(page.getByRole("link", { name: /Eastwind Home/ })).toHaveCount(0);
  // The tokens are in http-only cookies: page scripts can't read them.
  const cookies = await page.context().cookies();
  expect(cookies.find((c) => c.name === "solvestar_console")?.httpOnly).toBe(true);
  expect(await page.evaluate(() => document.cookie)).not.toContain("solvestar_console");
});

test("goes back to the page asked for after signing in", async ({ page }) => {
  await signIn(page, "olivia", "/console/eastwind-outdoor?status=escalated");

  await expect(page).toHaveURL("/console/eastwind-outdoor?status=escalated");
  await expect(page.getByRole("link", { name: "Escalated" })).toHaveAttribute("aria-current", "page");
});

test("lists a store's conversations and opens one with its audit trail", async ({ page }) => {
  await signIn(page, "olivia", "/console/eastwind-outdoor");

  const row = page.locator("tbody tr");
  await expect(row).toHaveCount(1);
  await expect(row).toContainText("escalated");
  await expect(row).toContainText("order_status");
  await expect(row).toContainText("5001");
  await row.getByRole("link").click();

  await expect(page.locator('[data-slot="status"]')).toHaveText("escalated");
  await expect(page.locator("li[data-role]")).toHaveCount(3);
  await expect(page.locator('li[data-role="customer"]')).toContainText("Where is my tent order?");
  await expect(page.getByText("conversation.escalated")).toBeVisible();

  await page.goBack();
  await page.getByRole("link", { name: "Resolved" }).click();
  await expect(page.getByText("No conversations.")).toBeVisible();
});

test("another store's pages are not found", async ({ page }) => {
  await signIn(page, "olivia");

  const response = await page.goto("/console/eastwind-home");

  expect(response?.status()).toBe(404);
});

test("a user without a console role is told so", async ({ page }) => {
  await signIn(page, "nobody");

  await expect(page.getByRole("alert")).toContainText("no console role");
});

test("signing out ends the session", async ({ page }) => {
  await signIn(page, "ada");
  await expect(page.getByRole("link", { name: /Eastwind Home/ })).toBeVisible();

  await page.getByRole("button", { name: "Sign out" }).click();

  await expect(page).toHaveURL("/");
  expect((await page.context().cookies()).map((c) => c.name)).not.toContain("solvestar_console");
  await page.goto("/console");
  await expect(page.locator("#username")).toBeVisible();
});

test("an altered session cookie means signing in again", async ({ page, context }) => {
  await context.addCookies([
    { name: "solvestar_console", value: "not-a-session", url: "http://localhost:3100" },
  ]);

  await page.goto("/console");

  await expect(page.locator("#username")).toBeVisible();
});

test("the escalation queue shows who has each chat and what's overdue", async ({ page }) => {
  await signIn(page, "olivia", "/console/eastwind-outdoor/escalations");

  const rows = page.locator("tbody tr");
  await expect(rows).toHaveCount(2);
  await expect(rows.first()).toContainText("(overdue)");
  await expect(rows.first()).toContainText("asked for a person");
  await expect(page.getByRole("link", { name: "Escalations" })).toHaveAttribute(
    "aria-current",
    "page",
  );
});

test("an agent takes over a chat, replies, and releases it", async ({ page, request }) => {
  await request.post("http://localhost:3199/test/reset");
  await signIn(page, "olivia", "/console/eastwind-outdoor/conversations/0b1c2d3e-0000-4000-8000-000000000002");
  const assigned = page.locator('[data-slot="assigned"]');
  await expect(assigned).toHaveText("nobody has it yet");

  await page.getByRole("button", { name: "Take over" }).click();
  await expect(assigned).toHaveText("you have it");
  await page.getByRole("textbox", { name: "Reply" }).fill("Hi, I'm Olivia. Let me look.");
  await page.getByRole("button", { name: "Send" }).click();

  await expect(page.locator('li[data-role="agent"]')).toContainText("Hi, I'm Olivia.");
  await expect(page.getByRole("textbox", { name: "Reply" })).toHaveValue("");
  await page.getByRole("button", { name: "Release" }).click();
  await expect(assigned).toHaveText("nobody has it yet");
  await expect(page.getByRole("textbox", { name: "Reply" })).toHaveCount(0);
});
