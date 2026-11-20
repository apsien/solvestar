import Link from "next/link";
import { notFound } from "next/navigation";

import { StoreNav } from "@/components/console/store-nav";
import { type ConversationRow, type Me, type Status, consoleApi, formatTime } from "@/lib/console/api";
import { cn } from "@/lib/utils";

const FILTERS: { label: string; status?: Status }[] = [
  { label: "All" },
  { label: "Active", status: "active" },
  { label: "Escalated", status: "escalated" },
  { label: "Resolved", status: "resolved" },
  { label: "Closed", status: "closed" },
];

export default async function StoreConversations({
  params,
  searchParams,
}: {
  params: Promise<{ store: string }>;
  searchParams: Promise<{ status?: string }>;
}) {
  const { store: storeId } = await params;
  const { status } = await searchParams;
  const me = await consoleApi<Me>("/me");
  const store = me === "forbidden" ? undefined : me.stores.find((s) => s.id === storeId);
  const filter = FILTERS.find((f) => f.status === status) ?? FILTERS[0];
  const query = filter.status ? `?status=${filter.status}` : "";
  const result = store
    ? await consoleApi<{ conversations: ConversationRow[] }>(
        `/stores/${encodeURIComponent(store.id)}/conversations${query}`,
      )
    : "forbidden";
  if (!store || me === "forbidden" || result === "forbidden") {
    notFound();
  }

  return (
    <>
      <h1 className="mb-4 text-2xl font-semibold">{store.name}</h1>
      <StoreNav store={store.id} current="" role={me.role} />
      <nav className="mb-4 flex flex-wrap gap-2 text-sm" aria-label="Filter by status">
        {FILTERS.map((f) => (
          <Link
            key={f.label}
            href={f.status ? `?status=${f.status}` : `/console/${store.id}`}
            aria-current={f === filter ? "page" : undefined}
            className={cn(
              "rounded-md border px-3 py-1",
              f === filter ? "bg-primary text-primary-foreground" : "bg-white hover:bg-accent",
            )}
          >
            {f.label}
          </Link>
        ))}
      </nav>
      {result.conversations.length === 0 ? (
        <p className="text-muted-foreground">No conversations.</p>
      ) : (
        <div className="overflow-x-auto rounded-lg border bg-white">
          <table className="w-full text-left text-sm">
            <thead className="border-b bg-muted text-xs text-muted-foreground uppercase">
              <tr>
                <th className="px-3 py-2">Last activity</th>
                <th className="px-3 py-2">Status</th>
                <th className="px-3 py-2">Intent</th>
                <th className="px-3 py-2">Last message</th>
                <th className="px-3 py-2">Ticket</th>
              </tr>
            </thead>
            <tbody>
              {result.conversations.map((c) => (
                <tr key={c.id} className="border-b last:border-0 hover:bg-accent">
                  <td className="px-3 py-2 whitespace-nowrap">
                    <Link
                      className="underline"
                      href={`/console/${store.id}/conversations/${c.id}`}
                    >
                      {formatTime(c.last_activity_at)}
                    </Link>
                  </td>
                  <td className="px-3 py-2">{c.status}</td>
                  <td className="px-3 py-2">{c.intent ?? "–"}</td>
                  <td className="max-w-md truncate px-3 py-2">
                    {c.last_message ? `${c.last_message.role}: ${c.last_message.text}` : "–"}
                  </td>
                  <td className="px-3 py-2">{c.ticket ?? "–"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
