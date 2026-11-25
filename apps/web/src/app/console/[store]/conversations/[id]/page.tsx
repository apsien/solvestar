import Link from "next/link";
import { notFound } from "next/navigation";
import { Fragment } from "react";

import { AutoRefresh } from "@/components/console/auto-refresh";
import { FinishForm } from "@/components/console/finish-form";
import { TakeoverPanel } from "@/components/console/takeover-panel";
import {
  type Conversation,
  type Me,
  type ShadowOutcome,
  type ShadowReply,
  consoleApi,
  formatTime,
} from "@/lib/console/api";
import { intentLabel } from "@/lib/console/labels";
import { cn } from "@/lib/utils";

const ROLE_STYLE: Record<string, string> = {
  customer: "bg-white",
  assistant: "bg-stone-100",
  agent: "bg-blue-50",
  system: "bg-amber-50 text-amber-900 text-sm",
};
const POLICY: Record<string, string> = {
  allow: "allowed",
  require_approval: "needs approval",
  deny: "the policy would deny it",
};

export default async function ConversationPage({
  params,
}: {
  params: Promise<{ store: string; id: string }>;
}) {
  const { store: storeId, id } = await params;
  const me = await consoleApi<Me>("/me");
  const store = me === "forbidden" ? undefined : me.stores.find((s) => s.id === storeId);
  const conversation = store
    ? await consoleApi<Conversation>(
        `/stores/${encodeURIComponent(store.id)}/conversations/${encodeURIComponent(id)}`,
      )
    : "forbidden";
  if (!store || me === "forbidden" || conversation === "forbidden") {
    notFound();
  }
  const escalated = conversation.status === "escalated";
  const shadow = conversation.shadow;

  return (
    <>
      <Link href={`/console/${store.id}/escalations`} className="text-sm underline">
        ← {store.name}
      </Link>
      <h1 className="mt-2 mb-1 text-2xl font-semibold">Conversation</h1>
      <dl className="mb-6 flex flex-wrap gap-x-6 gap-y-1 text-sm text-muted-foreground">
        <div>
          <dt className="inline">Status: </dt>
          <dd className="inline text-foreground" data-slot="status">
            {conversation.status}
          </dd>
        </div>
        <div>
          <dt className="inline">Intent: </dt>
          <dd className="inline text-foreground">{conversation.intent ?? "–"}</dd>
        </div>
        <div>
          <dt className="inline">Channel: </dt>
          <dd className="inline text-foreground">{conversation.channel}</dd>
        </div>
        <div>
          <dt className="inline">Started: </dt>
          <dd className="inline text-foreground">{formatTime(conversation.started_at)}</dd>
        </div>
        <div>
          <dt className="inline">Ticket: </dt>
          <dd className="inline text-foreground">{conversation.ticket ?? "none"}</dd>
        </div>
      </dl>
      {escalated && (
        <>
          <AutoRefresh seconds={3} />
          <TakeoverPanel
            store={store.id}
            id={conversation.id}
            assignedTo={conversation.assigned_to}
            me={me.username}
            supervisor={me.role !== "agent"}
          />
          {shadow && conversation.assigned_to === me.username && (
            <FinishForm store={store.id} id={conversation.id} />
          )}
        </>
      )}
      {shadow?.hidden && (
        <p className="mb-6 rounded-lg border border-dashed p-3 text-sm" data-slot="shadow-hidden">
          Shadow mode: the AI&apos;s would-be replies are hidden from whoever may answer this
          conversation, so they can&apos;t sway the answer. They&apos;re shown once it&apos;s
          finished.
        </p>
      )}
      {shadow?.outcome && <Outcome outcome={shadow.outcome} />}
      <div className="grid gap-8 lg:grid-cols-[2fr_1fr]">
        <section aria-labelledby="messages">
          <h2 id="messages" className="mb-3 font-semibold">
            Messages
          </h2>
          <ol className="space-y-2">
            {conversation.messages.map((m) => (
              <Fragment key={m.id}>
                <li
                  data-role={m.role}
                  className={cn("rounded-lg border p-3", ROLE_STYLE[m.role])}
                >
                  <p className="mb-1 text-xs text-muted-foreground">
                    {m.role} · {formatTime(m.at)}
                  </p>
                  <p className="whitespace-pre-wrap">{m.text}</p>
                </li>
                {shadow?.replies[m.id] && <WouldBe reply={shadow.replies[m.id]} />}
              </Fragment>
            ))}
          </ol>
          {shadow?.working && (
            <p className="mt-2 text-sm text-muted-foreground">
              The AI is still working on the latest message.
            </p>
          )}
        </section>
        <section aria-labelledby="audit">
          <h2 id="audit" className="mb-3 font-semibold">
            Audit trail
          </h2>
          <ol className="space-y-2 text-sm">
            {conversation.audit.map((e, i) => (
              <li key={i} className="rounded-lg border bg-white p-3">
                <p className="font-medium">{e.event}</p>
                <p className="text-xs text-muted-foreground">
                  {e.actor} · {formatTime(e.at)}
                </p>
                {Object.keys(e.details).length > 0 && (
                  <pre className="mt-2 overflow-x-auto text-xs whitespace-pre-wrap">
                    {JSON.stringify(e.details, null, 2)}
                  </pre>
                )}
              </li>
            ))}
          </ol>
        </section>
      </div>
    </>
  );
}

/** The AI's reply to a customer message in shadow mode, never sent. */
function WouldBe({ reply }: { reply: ShadowReply }) {
  return (
    <li data-role="shadow" className="ml-6 rounded-lg border border-dashed bg-stone-50 p-3">
      <p className="mb-1 text-xs text-muted-foreground">
        The AI would have replied (not sent) · {formatTime(reply.at)}
      </p>
      <p className="whitespace-pre-wrap">{reply.text}</p>
      {reply.actions.map((a, i) => (
        <p key={i} className={cn("mt-1 text-sm", a.policy === "deny" && "text-destructive")}>
          Would {a.action}: {POLICY[a.policy] ?? a.policy}
          {a.rules.length > 0 && ` (${a.rules.join(", ")})`}
        </p>
      ))}
      {reply.handed_over && (
        <p className="mt-1 text-sm">
          Would hand it to the team{reply.handover_reason ? `: ${reply.handover_reason}` : ""}
        </p>
      )}
    </li>
  );
}

function Outcome({ outcome }: { outcome: ShadowOutcome }) {
  const rows = [
    {
      name: "Intent",
      staff: intentLabel(outcome.intent),
      ai: outcome.ai_intent ? intentLabel(outcome.ai_intent) : "–",
      agreed: outcome.agreed.intent,
    },
    {
      name: "Action",
      staff: outcome.action,
      ai: outcome.ai_action,
      agreed: outcome.agreed.action,
    },
    {
      name: "Handed on",
      staff: outcome.handed_on ? "yes" : "no",
      ai: outcome.ai_handed_over ? "yes" : "no",
      agreed: outcome.agreed.handover,
    },
  ];
  return (
    <section
      aria-labelledby="outcome"
      className="mb-6 rounded-lg border bg-white p-4"
      data-slot="shadow-outcome"
    >
      <h2 id="outcome" className="font-semibold">
        Shadow mode: {outcome.agreed.all ? "the AI agreed" : "the AI disagreed"}
      </h2>
      <p className="mb-2 text-sm text-muted-foreground">
        Finished by {outcome.finished_by} · {formatTime(outcome.finished_at)}
      </p>
      <table className="text-sm">
        <thead>
          <tr className="text-left text-muted-foreground">
            <th className="pr-4 font-normal" />
            <th className="pr-4 font-normal">The team</th>
            <th className="pr-4 font-normal">The AI</th>
            <th className="font-normal" />
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.name}>
              <th className="pr-4 text-left font-medium">{row.name}</th>
              <td className="pr-4">{row.staff}</td>
              <td className="pr-4">{row.ai}</td>
              <td className={row.agreed ? "" : "text-destructive"}>
                {row.agreed ? "agreed" : "disagreed"}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
