// Canned api responses for the widget, intercepted in the browser.

import type { Page } from "@playwright/test";

export const API = "http://localhost:3199";
export const KEY = "wk_test";
export const WIDGET_URL = `/widget?key=${KEY}`;
export const DISCLOSURE =
  "You're chatting with Eastwind Outdoor's AI assistant. It can make mistakes, and you can ask for a person at any time.";

/** What /chat/messages answers, in order: an event stream, an error status, or a dropped
 *  connection. */
export type Reply = { events: [string, object][] } | { status: number; detail: string } | "drop";

export type History = {
  messages: { role: string; text: string }[];
  escalated: boolean;
  taken_over?: boolean;
};

export function stream(...events: [string, object][]): Reply {
  return { events };
}

/** A reply that streams `text` in two deltas and ends with `done`. */
export function answer(text: string, citations: object[] = [], streamed = text): Reply {
  const middle = Math.floor(streamed.length / 2);
  return stream(
    ["delta", { text: streamed.slice(0, middle) }],
    ["delta", { text: streamed.slice(middle) }],
    ["done", { text, citations, escalated: false }],
  );
}

export async function mockChat(
  page: Page,
  // history: what the history endpoint answers, or a function asked on each request.
  options: {
    replies?: Reply[];
    history?: History | (() => History);
    theme?: { color: string | null; logo_url: string | null };
  } = {},
) {
  const replies = [...(options.replies ?? [])];
  const calls: { path: string; body?: Record<string, unknown> }[] = [];
  let sessions = 0;
  await page.route(`${API}/chat/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const body = request.postData() ? JSON.parse(request.postData()!) : undefined;
    calls.push({ path, body });
    if (path === "/chat/widget") {
      return route.fulfill({
        json: {
          brand: "Eastwind Outdoor",
          disclosure: DISCLOSURE,
          allowed_origins: [],
          theme: options.theme ?? { color: null, logo_url: null },
        },
      });
    }
    if (path === "/chat/sessions") {
      sessions += 1;
      return route.fulfill({ json: { conversation: `chat_test${sessions}` } });
    }
    if (path === "/chat/messages") {
      const reply = replies.shift();
      if (!reply) {
        throw new Error("No scripted reply left");
      }
      if (reply === "drop") {
        return route.abort("connectionreset");
      }
      if ("status" in reply) {
        return route.fulfill({ status: reply.status, json: { detail: reply.detail } });
      }
      return route.fulfill({
        contentType: "text/event-stream",
        body: reply.events
          .map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`)
          .join(""),
      });
    }
    // GET /chat/conversations/<ref>/messages
    const history = typeof options.history === "function" ? options.history() : options.history;
    return route.fulfill({ json: history ?? { messages: [], escalated: false } });
  });
  return {
    calls,
    messages: () => calls.filter((call) => call.path === "/chat/messages").map((c) => c.body!),
    sessions: () => sessions,
  };
}
