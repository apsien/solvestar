"use client";

// Finishing a shadowed conversation (item 5.1): what the staff member did, compared with
// what the AI would have done. Nothing is chosen for them, so the form can't sway the
// answer. Submitted without React's form reset, so a refused form keeps its choices.

import { startTransition, useActionState, useState } from "react";

import { type ActionResult, finishShadowed } from "@/app/console/actions";
import { Button } from "@/components/ui/button";
import { INTENTS, intentLabel } from "@/lib/console/labels";

const ACTIONS: Record<string, string> = {
  none: "Answered, no change to an order",
  issue_refund: "Refunded",
  cancel_order: "Cancelled the order",
  update_shipping_address: "Changed the shipping address",
  create_return: "Started a return",
  handed_on: "Handed it on (a colleague, a specialist, another team)",
};
const FIELD = "rounded border bg-white px-2 py-1 text-sm";

export function FinishForm({ store, id }: { store: string; id: string }) {
  const [result, finish, finishing] = useActionState<ActionResult, FormData>(
    finishShadowed.bind(null, store, id),
    {},
  );
  const [action, setAction] = useState("");
  const change = action !== "" && action !== "none" && action !== "handed_on";

  return (
    <section aria-labelledby="finish" className="mb-6 rounded-lg border bg-white p-4">
      <h2 id="finish" className="font-semibold">
        Finish
      </h2>
      <p className="mb-3 text-sm text-muted-foreground">
        This conversation is in shadow mode. Record what you did when you&apos;re done: it&apos;s
        compared with what the AI would have done, the conversation is resolved, and its ticket
        solved.
      </p>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          const form = new FormData(event.currentTarget);
          startTransition(() => finish(form));
        }}
        className="flex flex-wrap items-end gap-3"
      >
        <label className="flex flex-col gap-1 text-sm">
          What it was about
          <select name="intent" defaultValue="" required className={FIELD}>
            <option value="" disabled>
              Choose…
            </option>
            {INTENTS.map((intent) => (
              <option key={intent} value={intent}>
                {intentLabel(intent)}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          What you did
          <select
            name="action"
            value={action}
            onChange={(event) => setAction(event.target.value)}
            required
            className={FIELD}
          >
            <option value="" disabled>
              Choose…
            </option>
            {Object.entries(ACTIONS).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        {change && (
          <label className="flex flex-col gap-1 text-sm">
            Order
            <input name="order_id" required placeholder="EO-101720" className={FIELD} />
          </label>
        )}
        {action === "issue_refund" && (
          <label className="flex flex-col gap-1 text-sm">
            Amount ($)
            <input
              name="amount"
              required
              inputMode="decimal"
              pattern="\d+(\.\d{1,2})?"
              placeholder="42.00"
              className={FIELD}
            />
          </label>
        )}
        <Button size="sm" disabled={finishing}>
          Finish
        </Button>
      </form>
      {result.error && (
        <p role="alert" className="mt-2 text-sm text-destructive">
          {result.error}
        </p>
      )}
    </section>
  );
}
