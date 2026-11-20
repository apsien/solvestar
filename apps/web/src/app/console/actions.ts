"use server";

// What the console's buttons do: take over, reply, release (api: console/routes.py). Each
// returns the api's reason if it refused, and refreshes the page.

import { refresh } from "next/cache";

import { consoleAction } from "@/lib/console/api";

export type ActionResult = { error?: string };

function conversationPath(store: string, id: string) {
  return `/stores/${encodeURIComponent(store)}/conversations/${encodeURIComponent(id)}`;
}

export async function takeOver(store: string, id: string): Promise<ActionResult> {
  const result = await consoleAction(`${conversationPath(store, id)}/takeover`);
  refresh();
  return result;
}

export async function release(store: string, id: string): Promise<ActionResult> {
  const result = await consoleAction(`${conversationPath(store, id)}/release`);
  refresh();
  return result;
}

export async function reply(
  store: string,
  id: string,
  _previous: ActionResult,
  form: FormData,
): Promise<ActionResult> {
  const text = String(form.get("text") ?? "").trim();
  if (!text) {
    return { error: "Write a reply first." };
  }
  const result = await consoleAction(`${conversationPath(store, id)}/messages`, { text });
  refresh();
  return result;
}
