"use client";

// Approve or reject a pending approval, with a note for the customer (required to reject).

import { useActionState } from "react";

import { type ActionResult, decide } from "@/app/console/actions";
import { Button } from "@/components/ui/button";

export function ApprovalDecision({ store, id }: { store: string; id: string }) {
  const [approved, approve, approving] = useActionState<ActionResult, FormData>(
    decide.bind(null, store, id, true),
    {},
  );
  const [rejected, reject, rejecting] = useActionState<ActionResult, FormData>(
    decide.bind(null, store, id, false),
    {},
  );
  const error = approved.error ?? rejected.error;

  return (
    <form className="space-y-2">
      <input
        name="note"
        aria-label="Note for the customer"
        placeholder="Note for the customer (needed to reject)"
        maxLength={1000}
        className="w-full rounded-md border px-3 py-1.5 text-sm"
      />
      <div className="flex gap-2">
        <Button size="sm" formAction={approve} disabled={approving || rejecting}>
          Approve
        </Button>
        <Button
          size="sm"
          variant="outline"
          formAction={reject}
          disabled={approving || rejecting}
        >
          Reject
        </Button>
      </div>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </form>
  );
}
