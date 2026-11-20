"use client";

// An escalated conversation's chat in the console: take it over, reply, release it.

import { useActionState } from "react";

import { type ActionResult, release, reply, takeOver } from "@/app/console/actions";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";

export function TakeoverPanel({
  store,
  id,
  assignedTo,
  me,
  supervisor,
}: {
  store: string;
  id: string;
  assignedTo: string | null;
  me: string;
  supervisor: boolean; // may release someone else's chat
}) {
  const [taken, take, taking] = useActionState<ActionResult>(() => takeOver(store, id), {});
  const [released, letGo, releasing] = useActionState<ActionResult>(() => release(store, id), {});
  const [sent, send, sending] = useActionState<ActionResult, FormData>(
    reply.bind(null, store, id),
    {},
  );
  const error = taken.error ?? released.error ?? sent.error;
  const mine = assignedTo === me;

  return (
    <section aria-labelledby="chat" className="mb-6 rounded-lg border bg-white p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 id="chat" className="font-semibold">
          Live chat:{" "}
          <span data-slot="assigned" className="font-normal">
            {mine ? "you have it" : assignedTo ? `${assignedTo} has it` : "nobody has it yet"}
          </span>
        </h2>
        <div className="flex gap-2">
          {!assignedTo && (
            <form action={take}>
              <Button size="sm" disabled={taking}>
                Take over
              </Button>
            </form>
          )}
          {assignedTo && (mine || supervisor) && (
            <form action={letGo}>
              <Button size="sm" variant="outline" disabled={releasing}>
                Release
              </Button>
            </form>
          )}
        </div>
      </div>
      {mine && (
        <form action={send} className="mt-3 space-y-2">
          <Textarea
            name="text"
            aria-label="Reply"
            placeholder="Reply to the customer"
            maxLength={4000}
            rows={3}
          />
          <Button size="sm" disabled={sending}>
            Send
          </Button>
        </form>
      )}
      {error && (
        <p role="alert" className="mt-2 text-sm text-destructive">
          {error}
        </p>
      )}
    </section>
  );
}
