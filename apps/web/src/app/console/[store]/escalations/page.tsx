import Link from "next/link";
import { notFound } from "next/navigation";

import { AutoRefresh } from "@/components/console/auto-refresh";
import { StoreNav } from "@/components/console/store-nav";
import { type Escalation, type Me, consoleApi, formatTime } from "@/lib/console/api";
import { cn } from "@/lib/utils";

export default async function Escalations({ params }: { params: Promise<{ store: string }> }) {
  const { store: storeId } = await params;
  const me = await consoleApi<Me>("/me");
  const store = me === "forbidden" ? undefined : me.stores.find((s) => s.id === storeId);
  const result = store
    ? await consoleApi<{ escalations: Escalation[] }>(
        `/stores/${encodeURIComponent(store.id)}/escalations`,
      )
    : "forbidden";
  if (!store || me === "forbidden" || result === "forbidden") {
    notFound();
  }

  return (
    <>
      <AutoRefresh seconds={10} />
      <h1 className="mb-4 text-2xl font-semibold">{store.name}</h1>
      <StoreNav store={store.id} current="/escalations" role={me.role} />
      {result.escalations.length === 0 ? (
        <p className="text-muted-foreground">Nothing is waiting for the team.</p>
      ) : (
        <div className="overflow-x-auto rounded-lg border bg-white">
          <table className="w-full text-left text-sm">
            <thead className="border-b bg-muted text-xs text-muted-foreground uppercase">
              <tr>
                <th className="px-3 py-2">Waiting since</th>
                <th className="px-3 py-2">First reply due</th>
                <th className="px-3 py-2">Reason</th>
                <th className="px-3 py-2">Live chat</th>
                <th className="px-3 py-2">Ticket</th>
              </tr>
            </thead>
            <tbody>
              {result.escalations.map((e) => (
                <tr key={e.id} className="border-b last:border-0 hover:bg-accent">
                  <td className="px-3 py-2 whitespace-nowrap">
                    <Link className="underline" href={`/console/${store.id}/conversations/${e.id}`}>
                      {formatTime(e.escalated_at)}
                    </Link>
                  </td>
                  <td
                    className={cn("px-3 py-2 whitespace-nowrap", e.overdue && "text-destructive")}
                  >
                    {e.due_at ? `${formatTime(e.due_at)}${e.overdue ? " (overdue)" : ""}` : "–"}
                  </td>
                  <td className="max-w-md truncate px-3 py-2">{e.reason ?? "–"}</td>
                  <td className="px-3 py-2">{e.assigned_to ?? "nobody yet"}</td>
                  <td className="px-3 py-2">{e.ticket ?? "–"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
