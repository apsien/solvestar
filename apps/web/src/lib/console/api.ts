// The api's console endpoints (apps/api: solvestar_api/console/routes.py), called by the
// Next.js server with the signed-in user's access token.

import "server-only";

import { cookies } from "next/headers";
import { notFound, redirect } from "next/navigation";

import { apiUrl } from "@/lib/chat";

import { SESSION_COOKIE, type Session, unseal } from "./session";

export type Role = "agent" | "supervisor" | "admin";
export type Store = { id: string; name: string };
export type Me = { username: string; name: string; role: Role; stores: Store[] };
export type Status = "active" | "escalated" | "resolved" | "closed";

type Summary = {
  id: string;
  channel: string;
  status: Status;
  intent: string | null;
  assigned_to: string | null;
  ticket: string | null;
  started_at: string;
};
export type ConversationRow = Summary & {
  last_activity_at: string;
  last_message: { role: string; text: string } | null;
};
export type Escalation = Summary & {
  escalated_at: string;
  reason: string | null;
  due_at: string | null; // the first-response deadline, in the store's support hours
  overdue: boolean;
};
export type PendingApproval = {
  id: string;
  conversation_id: string;
  change: string; // e.g. "refund $120.00 on order EO-200002"
  rules: { id: string; reason: string | null }[];
  requested_at: string;
  due_at: string;
};
export type PolicySource = {
  version: number;
  source: string;
  saved_by: string | null; // null: the store's policy.yaml
  saved_at: string | null;
  history: { version: number; saved_by: string; saved_at: string }[];
};
export type Theme = { color: string | null; logo_url: string | null };
// Rollout stages (solvestar_api/rollout.py): the store's default, and each intent's own
// stage, null where it takes the default.
export type Stage = "off" | "shadow" | "production";
export type StageSetting = { stage: Stage; updated_by: string | null; at: string | null };
export type Rollout = {
  stages: Stage[];
  default: StageSetting;
  intents: Record<string, StageSetting | null>;
};
// The business dashboard (solvestar_api/console/dashboard.py): a store's last days, in UTC.
export type EscalationReason = "customer_asked" | "abusive" | "high_risk" | "model" | "system";
export type Dashboard = {
  from: string; // a date, YYYY-MM-DD
  to: string;
  totals: {
    conversations: number;
    by_channel: Record<string, number>;
    by_intent: Record<string, number>;
    outcomes: number; // conversations resolved or handed to a person
    automated: number; // of those, resolved by the AI alone, never reopened
    automated_resolution_rate: number | null;
    escalations: number;
    escalations_by_reason: Record<EscalationReason, number>;
    resolved_by_ai: number;
    resolved_by_team: number;
    model_cost_usd: string;
    cost_per_resolution_usd: string | null;
  };
  daily: {
    date: string;
    conversations: number;
    escalations: number;
    resolved_by_ai: number;
    resolved_by_team: number;
    model_cost_usd: string;
  }[];
};
export type Conversation = Summary & {
  resolved_at: string | null;
  closed_at: string | null;
  messages: { id: string; role: string; text: string; at: string }[];
  audit: { at: string; actor: string; event: string; details: Record<string, unknown> }[];
  shadow: Shadow | null; // a shadowed conversation's AI side (item 5.1)
};

// Shadow mode (solvestar_api/console/routes.py, agent/agreement.py).
export type Compared = "intent" | "action" | "handover" | "all";
export type ShadowReply = {
  text: string;
  at: string;
  handed_over: boolean;
  handover_reason: string | null;
  actions: { action: string; policy: "allow" | "require_approval" | "deny"; rules: string[] }[];
};
export type ShadowOutcome = {
  finished_by: string;
  finished_at: string;
  intent: string;
  action: string;
  handed_on: boolean;
  ai_intent: string | null;
  ai_action: string;
  ai_handed_over: boolean;
  agreed: Record<Compared, boolean>;
};
export type Shadow = {
  hidden: boolean; // from whoever may answer it, until it's finished
  working: boolean; // a customer message the AI hasn't answered yet
  ai_intent: string | null;
  replies: Record<string, ShadowReply>; // by the customer message's id
  outcome: ShadowOutcome | null;
};
type Rates = {
  intent: string | null;
  conversations: number;
  agreed: Record<Compared, number>;
  rates: Record<Compared, number | null>;
};
export type ShadowReport = {
  days: number;
  target: number;
  intents: Rates[];
  total: Rates;
  denied: number;
  denied_actions: { conversation_id: string; at: string; action: string; rules: string[] }[];
  disagreements: {
    conversation_id: string;
    finished_at: string;
    finished_by: string;
    intent: string;
    ai_intent: string | null;
    action: string;
    ai_action: string;
    ai_handed_over: boolean;
    agreed: Record<Exclude<Compared, "all">, boolean>;
  }[];
};

/** The endpoint's answer, or "forbidden" (403). Signs in again on 401; 404 is not found. */
export async function consoleApi<T>(path: string): Promise<T | "forbidden"> {
  const session = unseal<Session>((await cookies()).get(SESSION_COOKIE)?.value);
  if (!session) {
    redirect("/auth/login");
  }
  const response = await fetch(`${apiUrl()}/console${path}`, {
    headers: { Authorization: `Bearer ${session.accessToken}` },
    cache: "no-store",
  });
  if (response.status === 401) {
    redirect("/auth/login");
  }
  if (response.status === 403) {
    return "forbidden";
  }
  if (response.status === 404) {
    notFound();
  }
  if (!response.ok) {
    throw new Error(`The api answered ${response.status} for /console${path}`);
  }
  return (await response.json()) as T;
}

/** Posts (or puts) to an endpoint; the api's `detail` if it refused. Signs in again on 401. */
export async function consoleAction(
  path: string,
  body?: object,
  method: "POST" | "PUT" = "POST",
): Promise<{ error?: string }> {
  const session = unseal<Session>((await cookies()).get(SESSION_COOKIE)?.value);
  if (!session) {
    redirect("/auth/login");
  }
  const response = await fetch(`${apiUrl()}/console${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${session.accessToken}`,
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });
  if (response.status === 401) {
    redirect("/auth/login");
  }
  if (!response.ok) {
    const detail = await response.json().catch(() => null);
    if (typeof detail?.detail === "string") {
      return { error: detail.detail };
    }
    // A request the api's validation refused (422): its first problem.
    const first = Array.isArray(detail?.detail) ? detail.detail[0] : null;
    return { error: first ? `${first.loc?.at(-1) ?? "input"}: ${first.msg}` : "That didn't work." };
  }
  return {};
}

const TIME = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "short" });

export function formatTime(iso: string): string {
  return TIME.format(new Date(iso));
}
