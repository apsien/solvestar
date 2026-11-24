import { type Page, expect, test } from "@playwright/test";

import { API, DISCLOSURE, KEY, WIDGET_URL, answer, mockChat, stream } from "./chat-mock";

// The widget's failure note (Next.js has its own, empty, role="alert" route announcer).
const failure = (page: Page) => page.locator('[data-slot="failure"]');
const RETURN_POLICY = "https://help.eastwind-outdoor.example/articles/return-policy";

test("shows the brand, the AI disclosure, and talk to a person before any message", async ({
  page,
}) => {
  const chat = await mockChat(page);
  await page.goto(WIDGET_URL);

  await expect(page.getByRole("heading", { name: "Eastwind Outdoor" })).toBeVisible();
  await expect(page.getByRole("note")).toHaveText(DISCLOSURE);
  await expect(page.getByRole("button", { name: "Talk to a person" })).toBeEnabled();
  await expect(page.getByText("Hi! I can help with orders")).toBeVisible();
  expect(chat.sessions()).toBe(0); // opening the chat doesn't start a conversation
});

test("sends a message and shows the reply as recorded, with its sources", async ({ page }) => {
  // The streamed text has a made-up link; the recorded reply (done) has only the help-center
  // link, and replaces it.
  const recorded = `Unused tents can be returned within 60 days. See the [Return policy](${RETURN_POLICY}).`;
  const streamed = `${recorded} Or try [this site](https://made-up.example).`;
  const chat = await mockChat(page, {
    replies: [answer(recorded, [{ url: RETURN_POLICY, title: "Return policy" }], streamed)],
  });
  await page.goto(WIDGET_URL);

  await page.getByRole("textbox", { name: "Message" }).fill("Can I return a tent I used once?");
  await page.keyboard.press("Enter");

  const reply = page.locator('[data-role="assistant"][data-final="true"]');
  await expect(reply).toContainText("Unused tents can be returned within 60 days.");
  await expect(reply).not.toContainText("this site");
  await expect(reply.getByRole("link", { name: "Return policy" }).first()).toHaveAttribute(
    "href",
    RETURN_POLICY,
  );
  await expect(page.getByText("Sources")).toBeVisible();
  await expect(page.locator('a[href="https://made-up.example"]')).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "Message" })).toHaveValue("");

  const [sent] = chat.messages();
  expect(sent.conversation).toBe("chat_test1");
  expect(sent.text).toBe("Can I return a tent I used once?");
  expect(sent.client_message_id).toEqual(expect.any(String));
});

test("shows that the assistant is working until the reply arrives", async ({ page }) => {
  await mockChat(page, { replies: [answer("Your order has shipped.")] });
  let release = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  await page.route(`${API}/chat/messages`, async (route) => {
    await held; // the reply is slow to arrive
    await route.fallback();
  });
  await page.goto(WIDGET_URL);

  await page.getByRole("textbox", { name: "Message" }).fill("Where is my order?");
  await page.getByRole("button", { name: "Send" }).click();

  await expect(page.getByText("Thinking…")).toBeVisible();
  await expect(page.getByRole("button", { name: "Talk to a person" })).toBeDisabled();
  release();
  await expect(page.getByText("Your order has shipped.")).toBeVisible();
  await expect(page.getByText("Thinking…")).toHaveCount(0);
});

test("talk to a person hands over and says so", async ({ page }) => {
  const chat = await mockChat(page, {
    replies: [
      stream(
        ["escalated", {}],
        ["delta", { text: "I've passed this to our support team." }],
        ["done", { text: "I've passed this to our support team.", citations: [], escalated: true }],
      ),
    ],
  });
  await page.goto(WIDGET_URL);

  await page.getByRole("button", { name: "Talk to a person" }).click();

  await expect(page.getByText("I'd like to talk to a person.")).toBeVisible();
  await expect(page.getByText("Our support team has this conversation.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Talk to a person" })).toBeDisabled();
  expect(chat.messages()[0]).toMatchObject({ action: "talk_to_person" });
  expect(chat.messages()[0].text).toBeUndefined();
});

test("a reload continues the conversation", async ({ page }) => {
  const chat = await mockChat(page, {
    replies: [answer("Hello! How can I help?"), answer("Sure.")],
    history: {
      messages: [
        { role: "customer", text: "Hi" },
        { role: "assistant", text: "Hello! How can I help?" },
      ],
      escalated: false,
    },
  });
  await page.goto(WIDGET_URL);
  await page.getByRole("textbox", { name: "Message" }).fill("Hi");
  await page.keyboard.press("Enter");
  await expect(page.getByText("Hello! How can I help?")).toBeVisible();

  await page.reload();

  await expect(page.getByText("Hello! How can I help?")).toBeVisible();
  await expect(page.locator('[data-role="customer"]')).toHaveText(["Hi"]);
  await page.getByRole("textbox", { name: "Message" }).fill("Thanks");
  await page.keyboard.press("Enter");
  await expect(page.getByText("Sure.")).toBeVisible();
  expect(chat.sessions()).toBe(1);
  expect(chat.messages().map((m) => m.conversation)).toEqual(["chat_test1", "chat_test1"]);
  expect(chat.calls.some((c) => c.path === "/chat/conversations/chat_test1/messages")).toBe(true);
});

test("a person who takes over answers in the chat", async ({ page }) => {
  let history = {
    messages: [
      { role: "customer", text: "I'd like to talk to a person." },
      { role: "assistant", text: "I've passed this to our support team." },
    ],
    escalated: true,
    taken_over: false,
  };
  await page.addInitScript((key) => {
    sessionStorage.setItem(`solvestar:conversation:${key}`, "chat_test1");
  }, KEY);
  const chat = await mockChat(page, {
    history: () => history,
    replies: [stream(["done", { text: "", citations: [], escalated: true }])],
  });
  await page.goto(WIDGET_URL);
  await expect(page.getByText("Our support team has this conversation.")).toBeVisible();

  // Olivia takes over in the console and replies: the widget finds it at its next check.
  history = {
    ...history,
    messages: [...history.messages, { role: "agent", text: "Hi, I'm Olivia." }],
    taken_over: true,
  };
  await expect(page.locator('[data-role="agent"]')).toHaveText("Hi, I'm Olivia.", {
    timeout: 10_000,
  });
  await expect(page.getByText("Support team", { exact: true })).toBeVisible();
  await expect(page.getByText("A person from our support team has joined the chat.")).toBeVisible();

  // The customer answers her: no reply from the assistant.
  await page.getByRole("textbox", { name: "Message" }).fill("Thanks, it's order EO-1001");
  await page.keyboard.press("Enter");
  await expect(page.locator('[data-role="customer"]').last()).toHaveText(
    "Thanks, it's order EO-1001",
  );
  await expect(page.getByRole("textbox", { name: "Message" })).toHaveValue("");
  await expect(page.locator('[data-role="assistant"]')).toHaveCount(2); // greeting, handoff
  await expect(page.getByText("Thinking…")).toHaveCount(0);
  expect(chat.messages().map((m) => m.text)).toEqual(["Thanks, it's order EO-1001"]);
});

test("the store's theme colours the header and shows its logo", async ({ page }) => {
  await page.route("https://cdn.example/**", (route) =>
    route.fulfill({ contentType: "image/svg+xml", body: "<svg xmlns='http://www.w3.org/2000/svg'/>" }),
  );
  await mockChat(page, { theme: { color: "#2f5d50", logo_url: "https://cdn.example/logo.svg" } });
  await page.goto(WIDGET_URL);

  const header = page.locator("header");
  await expect(header).toHaveCSS("background-color", "rgb(47, 93, 80)");
  await expect(header.locator("img")).toHaveAttribute("src", "https://cdn.example/logo.svg");
});

test("a logo that doesn't load is replaced by the chat icon", async ({ page }) => {
  await page.route("https://cdn.example/**", (route) => route.fulfill({ status: 404 }));
  await mockChat(page, { theme: { color: null, logo_url: "https://cdn.example/missing.png" } });
  await page.goto(WIDGET_URL);

  await expect(page.locator("header svg")).toBeVisible();
  await expect(page.locator("header img")).toHaveCount(0);
});

test("too many messages: asks to wait, and Retry sends the same message", async ({ page }) => {
  const chat = await mockChat(page, {
    replies: [{ status: 429, detail: "Too many messages; try again later" }, answer("Hello!")],
  });
  await page.goto(WIDGET_URL);
  await page.getByRole("textbox", { name: "Message" }).fill("Hi");
  await page.keyboard.press("Enter");

  await expect(failure(page)).toContainText("You're sending messages quickly");
  await page.getByRole("button", { name: "Retry" }).click();

  await expect(page.getByText("Hello!")).toBeVisible();
  await expect(failure(page)).toHaveCount(0);
  await expect(page.locator('[data-role="customer"]')).toHaveText(["Hi"]); // shown once
  const [first, retry] = chat.messages();
  expect(retry.client_message_id).toBe(first.client_message_id);
});

test("a busy service: says so, and Retry sends the same message", async ({ page }) => {
  const chat = await mockChat(page, {
    replies: [{ status: 503, detail: "The assistant is busy; try again in a moment" }, answer("Hello!")],
  });
  await page.goto(WIDGET_URL);
  await page.getByRole("textbox", { name: "Message" }).fill("Hi");
  await page.keyboard.press("Enter");

  await expect(failure(page)).toContainText("The assistant is busy right now");
  await page.getByRole("button", { name: "Retry" }).click();

  await expect(page.getByText("Hello!")).toBeVisible();
  await expect(failure(page)).toHaveCount(0);
  const [first, retry] = chat.messages();
  expect(retry.client_message_id).toBe(first.client_message_id);
});

test("a dropped connection: Retry finds the reply already recorded", async ({ page }) => {
  // The first send's connection drops; the server still answered it, so the retry (same id)
  // is a duplicate, and the widget reloads the conversation instead.
  const chat = await mockChat(page, {
    replies: ["drop", { status: 409, detail: "Duplicate message" }],
    history: {
      messages: [
        { role: "customer", text: "Where is my order?" },
        { role: "assistant", text: "It's on its way." },
      ],
      escalated: false,
    },
  });
  await page.goto(WIDGET_URL);
  await page.getByRole("textbox", { name: "Message" }).fill("Where is my order?");
  await page.keyboard.press("Enter");

  await expect(failure(page)).toContainText("couldn't reach the chat service");
  await page.getByRole("button", { name: "Retry" }).click();

  await expect(page.getByText("It's on its way.")).toBeVisible();
  await expect(failure(page)).toHaveCount(0);
  const [first, retry] = chat.messages();
  expect(retry.client_message_id).toBe(first.client_message_id);
});

test("a failed reply shows the error, and Retry sends a new message", async ({ page }) => {
  const chat = await mockChat(page, {
    replies: [
      stream(["error", { message: "Sorry, something went wrong. Please try again in a moment." }]),
      answer("Hello!"),
    ],
  });
  await page.goto(WIDGET_URL);
  await page.getByRole("textbox", { name: "Message" }).fill("Hi");
  await page.keyboard.press("Enter");

  await expect(failure(page)).toContainText("Sorry, something went wrong.");
  await page.getByRole("button", { name: "Retry" }).click();

  await expect(page.getByText("Hello!")).toBeVisible();
  const [first, retry] = chat.messages();
  expect(retry.client_message_id).not.toBe(first.client_message_id);
});

test("Shift+Enter adds a line instead of sending", async ({ page }) => {
  const chat = await mockChat(page);
  await page.goto(WIDGET_URL);
  const box = page.getByRole("textbox", { name: "Message" });

  await box.fill("First line");
  await box.press("Shift+Enter");
  await box.pressSequentially("second line");

  await expect(box).toHaveValue("First line\nsecond line");
  expect(chat.messages()).toHaveLength(0);
});

test("only the store's allowed sites may frame the widget", async ({ request }) => {
  const allowed = await request.get(`/widget?key=${KEY}`);
  const unknown = await request.get("/widget?key=wk_unknown");
  const storefront = await request.get("/demo/outdoor");

  expect(allowed.headers()["content-security-policy"]).toBe(
    "frame-ancestors 'self' http://localhost:3100",
  );
  expect(unknown.headers()["content-security-policy"]).toBe("frame-ancestors 'none'");
  expect(storefront.headers()["content-security-policy"]).toBe("frame-ancestors 'self'");
});

test("a widget lookup that failed is not remembered", async ({ request }) => {
  const key = `wk_flaky_${Date.now()}_${Math.random().toString(36).slice(2)}`;

  const whileDown = await request.get(`/widget?key=${key}`);
  const afterwards = await request.get(`/widget?key=${key}`);

  expect(whileDown.headers()["content-security-policy"]).toBe("frame-ancestors 'none'");
  expect(afterwards.headers()["content-security-policy"]).toBe(
    "frame-ancestors 'self' http://localhost:3100",
  );
});

test("the storefront's chat button opens and closes the widget", async ({ page }) => {
  await mockChat(page);
  await page.goto("/demo/outdoor");
  const frame = page.locator("iframe.solvestar-frame");
  await expect(frame).toBeHidden();

  await page.getByRole("button", { name: "Open chat" }).click();

  await expect(frame).toBeVisible();
  const widget = page.frameLocator("iframe.solvestar-frame");
  await expect(widget.getByRole("heading", { name: "Eastwind Outdoor" })).toBeVisible();
  await widget.getByRole("button", { name: "Close chat" }).click();
  await expect(frame).toBeHidden();
  await expect(page.getByRole("button", { name: "Open chat" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
});

test("a notice says what was removed from the message, before the reply", async ({ page }) => {
  const notice =
    "For your security, I removed a card number from your message. Please don't share card numbers, passwords, or ID numbers in this chat.";
  await mockChat(page, {
    replies: [
      stream(
        ["notice", { text: notice }],
        ["delta", { text: "I can help with that." }],
        ["done", { text: "I can help with that.", citations: [], escalated: false }],
      ),
    ],
  });
  await page.goto(WIDGET_URL);

  await page.getByRole("textbox", { name: "Message" }).fill("Refund to 4111 1111 1111 1111");
  await page.keyboard.press("Enter");

  const replies = page.locator('[data-role="assistant"]');
  await expect(replies.last()).toContainText("I can help with that.");
  await expect(replies.nth(-2)).toContainText("For your security, I removed a card number");
});
