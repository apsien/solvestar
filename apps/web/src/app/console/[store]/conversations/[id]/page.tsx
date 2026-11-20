import Link from "next/link";
import { notFound } from "next/navigation";

import { AutoRefresh } from "@/components/console/auto-refresh";
import { TakeoverPanel } from "@/components/console/takeover-panel";
import { type Conversation, type Me, consoleApi, formatTime } from "@/lib/console/api";
import { cn } from "@/lib/utils";

const ROLE_STYLE: Record<string, string> = {
  customer: "bg-white",
  assistant: "bg-stone-100",
  agent: "bg-blue-50",
  system: "bg-amber-50 text-amber-900 text-sm",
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
        </>
      )}
      <div className="grid gap-8 lg:grid-cols-[2fr_1fr]">
        <section aria-labelledby="messages">
          <h2 id="messages" className="mb-3 font-semibold">
            Messages
          </h2>
          <ol className="space-y-2">
            {conversation.messages.map((m, i) => (
              <li
                key={i}
                data-role={m.role}
                className={cn("rounded-lg border p-3", ROLE_STYLE[m.role])}
              >
                <p className="mb-1 text-xs text-muted-foreground">
                  {m.role} · {formatTime(m.at)}
                </p>
                <p className="whitespace-pre-wrap">{m.text}</p>
              </li>
            ))}
          </ol>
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
