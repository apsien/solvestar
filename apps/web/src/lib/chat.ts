// The SolveStar chat endpoints, as the widget uses them (apps/api: solvestar_api/chat/routes.py).

/** The api's address, read on the server when a page is served (SOLVESTAR_API_URL), so one
 * build runs behind any address; the widget page passes it to the browser. */
export function apiUrl(): string {
  return process.env.SOLVESTAR_API_URL ?? "http://localhost:8000";
}
const WIDGET_KEY_HEADER = "X-Widget-Key";

export type Theme = { color: string | null; logo_url: string | null }; // null: the defaults
export type WidgetInfo = {
  brand: string;
  disclosure: string;
  allowed_origins: string[];
  theme?: Theme;
};
export type Citation = { url: string; title: string };
// agent: a person on the support team who took over the chat in the console.
export type HistoryMessage = { role: "customer" | "assistant" | "agent"; text: string };
export type History = { messages: HistoryMessage[]; escalated: boolean; taken_over: boolean };

export type ChatEvent =
  | { type: "notice"; text: string } // card numbers, IDs, or passwords removed from the message
  | { type: "delta"; text: string }
  | { type: "status"; text: string }
  | { type: "escalated" }
  | { type: "done"; text: string; citations: Citation[]; escalated: boolean }
  | { type: "error"; message: string };

export type NewMessage = {
  conversation: string;
  text?: string;
  action?: "talk_to_person";
  client_message_id: string;
};

/** A response other than 200, with the api's `detail`. */
export class ChatError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function getWidget(api: string, key: string): Promise<WidgetInfo> {
  return json(await fetch(`${api}/chat/widget`, { headers: headers(key) }));
}

export async function startConversation(api: string, key: string): Promise<string> {
  const response = await fetch(`${api}/chat/sessions`, {
    method: "POST",
    headers: headers(key),
  });
  return (await json<{ conversation: string }>(response)).conversation;
}

export async function getHistory(api: string, key: string, conversation: string): Promise<History> {
  return json(
    await fetch(`${api}/chat/conversations/${encodeURIComponent(conversation)}/messages`, {
      headers: headers(key),
    }),
  );
}

/** Sends a message and yields the reply's events as they arrive. */
export async function* sendMessage(api: string, key: string, message: NewMessage): AsyncGenerator<ChatEvent> {
  const response = await fetch(`${api}/chat/messages`, {
    method: "POST",
    headers: { ...headers(key), "Content-Type": "application/json" },
    body: JSON.stringify(message),
  });
  if (!response.ok || !response.body) {
    throw await error(response);
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) {
      return;
    }
    buffer += value;
    let end: number;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const event = parseEvent(buffer.slice(0, end));
      buffer = buffer.slice(end + 2);
      if (event) {
        yield event;
      }
    }
  }
}

/** One Server-Sent Event block; null for a keepalive comment. */
export function parseEvent(block: string): ChatEvent | null {
  let name = "";
  let data = "";
  for (const line of block.split("\n")) {
    if (line.startsWith("event: ")) {
      name = line.slice(7);
    } else if (line.startsWith("data: ")) {
      data += line.slice(6);
    }
  }
  if (!name) {
    return null;
  }
  return { type: name, ...JSON.parse(data || "{}") } as ChatEvent;
}

function headers(key: string): Record<string, string> {
  return { [WIDGET_KEY_HEADER]: key };
}

async function json<T>(response: Response): Promise<T> {
  if (!response.ok) {
    throw await error(response);
  }
  return response.json() as Promise<T>;
}

async function error(response: Response): Promise<ChatError> {
  let detail = response.statusText;
  try {
    const body = await response.json();
    if (typeof body.detail === "string") {
      detail = body.detail;
    }
  } catch {
    // not JSON
  }
  return new ChatError(response.status, detail);
}
