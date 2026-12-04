import { readFileSync } from "node:fs";

import { expect, test } from "@playwright/test";

import { withPublicPassword } from "../../src/lib/public-password";

// The home page and the tour (/try, docs/TRY_SOLVESTAR.md), with this environment's addresses
// in place of the demo's: the site's own, the api's (here the mock), and the local inbox.

test("the home page introduces SolveStar and links to the tour", async ({ page }) => {
  await page.goto("/");

  await expect(page.getByRole("heading", { name: "SolveStar", level: 1 })).toBeVisible();
  await expect(page.getByText("AI customer support for online stores")).toBeVisible();
  const video = page.getByRole("link", { name: "Video Walkthrough" });
  await expect(video).toHaveAttribute("href", "https://youtu.be/Qm2rES4doyc");
  await expect(video).toHaveAttribute("target", "_blank");
  for (const item of [
    "Answers customers' queries (returns, refunds, etc.)",
    "Processes customer requests within the store's rules",
    "Hands over to the support team when required",
  ]) {
    await expect(page.getByText(item)).toBeVisible();
  }
  await expect(page.getByText("This is a live demo with two stores")).toBeVisible();
  await expect(page.getByRole("link", { name: "Eastwind Outdoor" })).toHaveAttribute(
    "href",
    "/demo/outdoor",
  );
  await expect(page.getByRole("link", { name: "The console" })).toHaveAttribute("href", "/console");

  await page.getByRole("link", { name: "Take the tour" }).click();
  await expect(page).toHaveURL("/try");
  await expect(page.getByRole("heading", { name: "Try SolveStar", level: 1 })).toBeVisible();
});

test("the tour shows the guide with this environment's addresses", async ({ page }) => {
  await page.goto("/try");

  await expect(page.getByRole("heading", { name: "1. Ask the store a question" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "3.2 A refund that needs approval" })).toBeVisible();
  // The tables, as tables.
  const signIns = page.getByRole("table").filter({ hasText: "Supervisor" });
  await expect(signIns.getByRole("row")).toHaveCount(5);
  await expect(signIns.getByRole("cell", { name: "sam", exact: true })).toBeVisible();

  const store = page.getByRole("link", { name: "Eastwind Outdoor's website" }).first();
  await expect(store).toHaveAttribute("href", "http://localhost:3150/demo/outdoor");
  await expect(store).toHaveAttribute("target", "_blank");
  await expect(page.getByRole("link", { name: "email inbox" }).first()).toHaveAttribute(
    "href",
    "http://localhost:8025/",
  );
  await expect(page.getByRole("link", { name: "Eastwind Outdoor's dashboard" })).toHaveAttribute(
    "href",
    "http://localhost:3150/console/eastwind-outdoor/dashboard",
  );
  await expect(page.getByRole("link", { name: "Grafana" })).toHaveAttribute(
    "href",
    "http://localhost:3001/",
  );
  expect(await page.content()).not.toContain("app.solvestar.appliedaieng.com");
});

// The test server publishes "test-password", as the demo publishes its own (4.11).
test("the demo's published password is on the home page and the tour, but not ada's", async ({
  page,
}) => {
  await page.goto("/");
  await expect(page.getByText("Sign in as sam (supervisor) or olivia (agent)")).toContainText(
    "test-password",
  );

  await page.goto("/try");
  const text = await page.locator("main").innerText();
  expect(text).toContain("the password test-password");
  expect(text).not.toContain("the console password from your host");
  expect(text).not.toContain("the inbox password from your host");
  expect(text).toContain("sign in as ada with the admin password from your host");
});

test("without a published password, the tour says to ask the host", () => {
  const guide = readFileSync("../../docs/TRY_SOLVESTAR.md", "utf8");

  expect(withPublicPassword(guide, undefined)).toBe(guide);
  expect(guide.match(/the console password from your host/g)).toHaveLength(6);
  expect(guide.match(/the inbox password from your host/g)).toHaveLength(4);
  // Every mention of a password from the host is one of the three phrases.
  expect(guide.match(/from your host/g)).toHaveLength(13);
  expect(withPublicPassword(guide, "x")).not.toContain("the console password from your host");
});
