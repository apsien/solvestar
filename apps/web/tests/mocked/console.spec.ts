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

test("behind CloudFront, sign-in comes back to the HTTPS address", async ({ request }) => {
  // The load balancer behind CloudFront is reached over HTTP and says so; CloudFront's header wins.
  const response = await request.get("/auth/login", {
    headers: {
      host: "d123.cloudfront.net",
      "x-forwarded-proto": "http",
      "cloudfront-forwarded-proto": "https",
    },
    maxRedirects: 0,
  });

  const authorize = new URL(response.headers()["location"]);
  expect(authorize.searchParams.get("redirect_uri")).toBe("https://d123.cloudfront.net/auth/callback");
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

test("signing out ends the session and asks to sign in again", async ({ page }) => {
  await signIn(page, "ada");
  await expect(page.getByRole("link", { name: /Eastwind Home/ })).toBeVisible();

  await page.getByRole("button", { name: "Sign out" }).click();

  // Back to the console, which sends the signed-out user on to sign in: ready for the next.
  await expect(page.locator("#username")).toBeVisible();
  expect((await page.context().cookies()).map((c) => c.name)).not.toContain("solvestar_console");
});

test("an altered session cookie means signing in again", async ({ page, context }) => {
  await context.addCookies([
    { name: "solvestar_console", value: "not-a-session", url: "http://localhost:3150" },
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
  await request.post("http://localhost:3199/test/reset?what=chat");
  await signIn(page, "olivia", "/console/eastwind-outdoor/conversations/0b1c2d3e-0000-4000-8000-000000000002");
  const assigned = page.locator('[data-slot="assigned"]');
  await expect(assigned).toHaveText("nobody has it yet");
  await page.waitForLoadState("networkidle"); // the page's scripts have taken over its forms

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

test("an agent sees no approvals, dashboard, or settings", async ({ page }) => {
  await signIn(page, "olivia", "/console/eastwind-outdoor/escalations");

  await expect(page.getByRole("link", { name: "Escalations" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Approvals" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Dashboard" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Settings" })).toHaveCount(0);
  // Opened by their address: said plainly, with the views the agent has.
  await page.goto("/console/eastwind-outdoor/approvals");
  await expect(page.locator('[data-slot="role-needed"]')).toHaveText(
    "Approvals is only for supervisors and admins. You're signed in as an agent.",
  );
  await expect(page.getByRole("link", { name: "Escalations" })).toBeVisible();
  await page.goto("/console/eastwind-outdoor/dashboard");
  await expect(page.locator('[data-slot="role-needed"]')).toHaveText(
    "Dashboard is only for supervisors and admins. You're signed in as an agent.",
  );
});

test("a supervisor is told the settings are for admins", async ({ page }) => {
  await signIn(page, "sam", "/console/eastwind-outdoor/settings");

  await expect(page.locator('[data-slot="role-needed"]')).toHaveText(
    "Settings is only for admins. You're signed in as a supervisor.",
  );
  await expect(page.getByRole("link", { name: "Approvals" })).toBeVisible();
});

test("a supervisor sees the store's dashboard and changes its period", async ({ page }) => {
  await signIn(page, "sam", "/console/eastwind-outdoor");
  await page.getByRole("link", { name: "Dashboard" }).click();

  await expect(page).toHaveURL("/console/eastwind-outdoor/dashboard");
  await expect(page.getByRole("link", { name: "30 days" })).toHaveAttribute("aria-current", "page");
  await expect(page.locator('[data-slot="conversations"] dd').first()).toHaveText("120");
  await expect(page.locator('[data-slot="automated"]')).toContainText("66.7%");
  await expect(page.locator('[data-slot="automated"]')).toContainText("60 of 90 with an outcome");
  await expect(page.locator('[data-slot="escalations"]')).toContainText("60 resolved by the AI, 30 by the team");
  await expect(page.locator('[data-slot="cost"] dd')).toHaveText("$1.20");
  await expect(page.locator('[data-slot="cost-per-resolution"] dd').first()).toHaveText("$0.01");
  await expect(page.locator('[data-slot="by-intent"]')).toContainText("order_status60");
  await expect(page.locator('[data-slot="by-reason"]')).toContainText("The customer asked for a person30");
  const charts = page.locator('[data-slot="chart"]');
  await expect(charts).toHaveCount(3);
  await expect(charts.first().locator("svg[role=img] g")).toHaveCount(30); // a bar a day
  await expect(charts.nth(1)).toContainText("Resolved by the team");

  await page.getByRole("link", { name: "7 days" }).click();
  await expect(page).toHaveURL("/console/eastwind-outdoor/dashboard?days=7");
  await expect(page.locator('[data-slot="conversations"] dd').first()).toHaveText("28");
  await expect(charts.first().locator("svg[role=img] g")).toHaveCount(7);
  await expect(page.getByText("Nov 14 to Nov 20 (UTC)")).toBeVisible();
});

test("a supervisor decides an approval, with a note to reject", async ({ page, request }) => {
  await request.post("http://localhost:3199/test/reset?what=decisions");
  await signIn(page, "sam", "/console/eastwind-outdoor/approvals");
  const approval = page.locator('[data-slot="approval"]');
  await expect(approval).toContainText("refund $120.00 on order EO-200002"); // capitalised in CSS
  await expect(approval).toContainText("refund-approval-amount: Refunds over $100");
  await expect(approval).toContainText(/Requested Nov 20, 2026, .+ · Due Nov 21, 2026, /);
  await expect(page.getByRole("link", { name: "Settings" })).toHaveCount(0);
  await page.waitForLoadState("networkidle"); // the page's scripts have taken over its forms

  await approval.getByRole("button", { name: "Reject" }).click();
  await expect(approval.getByRole("alert")).toHaveText("A rejection needs a note for the customer.");
  await approval.getByRole("textbox", { name: "Note for the customer" }).fill("Looks fine");
  await approval.getByRole("button", { name: "Approve" }).click();

  await expect(page.getByText("No changes are waiting for a decision.")).toBeVisible();
  const decisions = await (await request.get("http://localhost:3199/test/decisions")).json();
  expect(decisions).toEqual([
    { id: "a1b2c3d4-0000-4000-8000-000000000001", approved: true, note: "Looks fine", by: "sam" },
  ]);
});

test("an admin sets the rollout stages", async ({ page, request }) => {
  await request.post("http://localhost:3199/test/reset?what=rollout");
  await signIn(page, "ada", "/console/eastwind-home/settings");
  const rollout = page.locator('section[aria-labelledby="rollout"]');
  await expect(rollout.getByRole("heading", { name: "Rollout stages" })).toBeVisible();
  await page.waitForLoadState("networkidle"); // the page's scripts have taken over its forms

  const all = rollout.locator('tr[data-intent="*"]');
  await all.getByRole("combobox").selectOption("shadow");
  await all.getByRole("button", { name: "Save" }).click();
  await expect(all.getByText("Set by ada")).toBeVisible();
  await expect(all.getByRole("combobox")).toHaveValue("shadow"); // shows what was saved
  for (const stage of ["off", "shadow"]) {
    await all.getByRole("combobox").selectOption(stage);
    await all.getByRole("button", { name: "Save" }).click();
    await page.waitForLoadState("networkidle"); // the save and the page it returns are done
    await expect(all.getByRole("combobox")).toHaveValue(stage);
  }
  const status = rollout.locator('tr[data-intent="order_status"]');
  await expect(status.getByRole("combobox")).toHaveValue("default");
  await expect(status.getByRole("option", { name: "Store default (shadow)" })).toBeAttached();
  await status.getByRole("combobox").selectOption("production");
  await status.getByRole("button", { name: "Save" }).click();
  await expect(status.getByText("Set by ada")).toBeVisible();
  await expect(status.getByRole("combobox")).toHaveValue("production");

  const saved = await (
    await request.get("http://localhost:3199/console/stores/eastwind-home/rollout", {
      headers: { Authorization: "Bearer token-ada" },
    })
  ).json();
  expect(saved.default.stage).toBe("shadow");
  expect(saved.intents.order_status.stage).toBe("production");
  expect(saved.intents.returns_refunds).toBeNull();
});

test("an admin sets the widget's theme and saves a policy version", async ({ page, request }) => {
  await request.post("http://localhost:3199/test/reset?what=settings");
  await signIn(page, "ada", "/console/eastwind-home/settings");
  await expect(page.locator('[data-slot="policy-version"]')).toContainText(
    "Version 2, from the store's policy file",
  );
  await page.waitForLoadState("networkidle"); // the page's scripts have taken over its forms

  await page.getByRole("checkbox").check();
  await page.getByLabel("Colour", { exact: true }).fill("#9a4a2f");
  await page.getByLabel(/Logo URL/).fill("https://cdn.example/home.png");
  await page.getByRole("button", { name: "Save theme" }).click();
  await expect(page.getByText("Saved.", { exact: true })).toBeVisible();

  const policy = page.getByRole("textbox", { name: "Policy" });
  await policy.fill("version: 2\nrules: []\n");
  await page.getByRole("button", { name: "Save as version 3" }).click();
  const policySection = page.locator('section[aria-labelledby="policy"]');
  await expect(policySection.getByRole("alert")).toContainText("Not a valid policy");
  await policy.fill("version: 2\nrules: []\ndefaults:\n  issue_refund: deny\n");
  await page.getByRole("button", { name: "Save as version 3" }).click();

  await expect(page.locator('[data-slot="policy-version"]')).toContainText("Version 3, saved by ada");
  await expect(policy).toHaveValue(/^version: 3\n/);
  await expect(page.getByRole("button", { name: "Save as version 4" })).toBeVisible();
  const theme = await (
    await request.get("http://localhost:3199/console/stores/eastwind-home/theme", {
      headers: { Authorization: "Bearer token-ada" },
    })
  ).json();
  expect(theme).toEqual({ color: "#9a4a2f", logo_url: "https://cdn.example/home.png" });
});

test("a staff member finishes a shadowed conversation, seeing the AI's reply only then", async ({
  page,
  request,
}) => {
  await request.post("http://localhost:3199/test/reset?what=shadow");
  await signIn(page, "olivia", "/console/eastwind-outdoor/conversations/0b1c2d3e-0000-4000-8000-000000000003");
  await expect(page.locator('[data-slot="shadow-hidden"]')).toBeVisible();
  await expect(page.locator('li[data-role="shadow"]')).toHaveCount(0);
  await page.waitForLoadState("networkidle"); // the page's scripts have taken over its forms

  await page.getByRole("button", { name: "Take over" }).click();
  await expect(page.locator('[data-slot="assigned"]')).toHaveText("you have it");
  await page.getByLabel("What it was about").selectOption("returns_refunds");
  await page.getByLabel("What you did").selectOption("issue_refund");
  await page.getByLabel("Order", { exact: true }).fill("EO-1043");
  await page.getByLabel("Amount ($)").fill("41.00");
  await page.getByRole("button", { name: "Finish" }).click();

  const outcome = page.locator('[data-slot="shadow-outcome"]');
  await expect(outcome).toContainText("Shadow mode: the AI agreed");
  await expect(outcome).toContainText("refund $41.00 on order EO-1043");
  await expect(page.locator('[data-slot="status"]')).toHaveText("resolved");
  const wouldBe = page.locator('li[data-role="shadow"]');
  await expect(wouldBe).toContainText("I've refunded $42.00 on EO-1043.");
  await expect(wouldBe).toContainText("Would refund $42.00 on order EO-1043: allowed (refund-small)");
});

test("a supervisor reads the shadow report; an agent can't", async ({ page }) => {
  await signIn(page, "sam", "/console/eastwind-outdoor/shadow");

  const table = page.locator('[data-slot="agreement"]');
  await expect(table.locator("tbody tr")).toHaveCount(3);
  await expect(table.locator("tbody tr").first()).toContainText("Returns refunds");
  await expect(table.locator("tbody tr").first().locator("td.text-destructive")).toHaveText("50%");
  await expect(table.locator("tbody tr").last()).toContainText("66.7%");
  await expect(page.locator('[data-slot="denied"]')).toContainText("1 in the period");
  const disagreements = page.locator('[data-slot="disagreements"]');
  await expect(disagreements).toContainText(
    "Action: the team chose “refund $30.00 on order EO-1043”; the AI chose “no change”",
  );
  await page.getByRole("link", { name: "7 days" }).click();
  await expect(page).toHaveURL("/console/eastwind-outdoor/shadow?days=7");
  await expect(page.getByText("finished in the last 7 days")).toBeVisible();

  await disagreements.getByRole("link").click();
  await expect(page.locator("h1")).toHaveText("Conversation");
});

test("an agent is told the shadow report is for supervisors", async ({ page }) => {
  await signIn(page, "olivia", "/console/eastwind-outdoor/shadow");

  await expect(page.getByText("Shadow report is only for")).toBeVisible();
  await expect(page.getByRole("link", { name: "Shadow report" })).toHaveCount(0);
});
