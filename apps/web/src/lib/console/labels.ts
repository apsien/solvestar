// Names for people, shared by the console's server pages and its forms (which can't import
// api.ts: it reads the session cookie).

// The triage's intents (solvestar_api/agent/triage.py).
export const INTENTS = [
  "order_status",
  "shipping_delivery",
  "returns_refunds",
  "damaged_defective",
  "warranty",
  "order_change_cancel",
  "product_question",
  "account",
  "other",
] as const;

export function intentLabel(intent: string): string {
  const words = intent.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}
