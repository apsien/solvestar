"use server";

// What the console's buttons do (api: console/routes.py): take over, reply, release; decide
// an approval; save the widget's theme or a new policy version. Each returns the api's
// reason if it refused, and refreshes the page.

import { refresh } from "next/cache";

import { consoleAction } from "@/lib/console/api";

export type ActionResult = { error?: string; saved?: string };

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

export async function decide(
  store: string,
  id: string,
  approved: boolean,
  _previous: ActionResult,
  form: FormData,
): Promise<ActionResult> {
  const note = String(form.get("note") ?? "").trim() || null;
  if (!approved && !note) {
    return { error: "A rejection needs a note for the customer." };
  }
  const result = await consoleAction(
    `/stores/${encodeURIComponent(store)}/approvals/${encodeURIComponent(id)}/decision`,
    { approved, note },
  );
  refresh();
  return result;
}

export async function saveTheme(
  store: string,
  _previous: ActionResult,
  form: FormData,
): Promise<ActionResult> {
  const value = (name: string) => String(form.get(name) ?? "").trim() || null;
  const color = form.get("use_color") ? value("color") : null;
  const result = await consoleAction(
    `/stores/${encodeURIComponent(store)}/theme`,
    { color, logo_url: value("logo_url") },
    "PUT",
  );
  refresh();
  return result.error ? result : { saved: "Saved." };
}

/** A rollout stage for an intent, or the store's default ("*"); "default" for an intent
 *  means it takes the store's default again. */
export async function saveStage(
  store: string,
  intent: string,
  _previous: ActionResult,
  form: FormData,
): Promise<ActionResult> {
  const stage = String(form.get("stage") ?? "");
  const result = await consoleAction(
    `/stores/${encodeURIComponent(store)}/rollout`,
    { intent, stage: stage === "default" ? null : stage },
    "PUT",
  );
  refresh();
  return result.error ? result : { saved: "Saved." };
}

export async function savePolicy(
  store: string,
  basedOn: number,
  _previous: ActionResult,
  form: FormData,
): Promise<ActionResult> {
  const result = await consoleAction(
    `/stores/${encodeURIComponent(store)}/policy`,
    { source: String(form.get("source") ?? ""), based_on: basedOn },
    "PUT",
  );
  refresh();
  return result.error ? result : { saved: "Saved as a new version." };
}
