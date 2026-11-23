import Link from "next/link";
import { notFound } from "next/navigation";

import { ApprovalDecision } from "@/components/console/approval-decision";
import { AutoRefresh } from "@/components/console/auto-refresh";
import { RoleNeeded, StoreNav } from "@/components/console/store-nav";
import { type Me, type PendingApproval, consoleApi, formatTime } from "@/lib/console/api";

// Changes the store's policy sends for a supervisor's decision (FLOWS.md F5). A decision
// goes to the approval's workflow, which makes an approved change and tells the customer.
export default async function Approvals({ params }: { params: Promise<{ store: string }> }) {
  const { store: storeId } = await params;
  const me = await consoleApi<Me>("/me");
  const store = me === "forbidden" ? undefined : me.stores.find((s) => s.id === storeId);
  const result = store
    ? await consoleApi<{ approvals: PendingApproval[] }>(
        `/stores/${encodeURIComponent(store.id)}/approvals`,
      )
    : "forbidden";
  if (!store || me === "forbidden") {
    notFound();
  }
  if (result === "forbidden") {
    return <RoleNeeded store={store} current="/approvals" role={me.role} />;
  }

  return (
    <>
      <AutoRefresh seconds={10} />
      <h1 className="mb-4 text-2xl font-semibold">{store.name}</h1>
      <StoreNav store={store.id} current="/approvals" role={me.role} />
      {result.approvals.length === 0 ? (
        <p className="text-muted-foreground">No changes are waiting for a decision.</p>
      ) : (
        <ul className="space-y-3">
          {result.approvals.map((a) => (
            <li key={a.id} data-slot="approval" className="rounded-lg border bg-white p-4">
              <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
                <p className="font-medium first-letter:uppercase">{a.change}</p>
                <p className="text-sm text-muted-foreground">
                  Requested {formatTime(a.requested_at)} · Due {formatTime(a.due_at)} ·{" "}
                  <Link
                    className="underline"
                    href={`/console/${store.id}/conversations/${a.conversation_id}`}
                  >
                    conversation
                  </Link>
                </p>
              </div>
              <ul className="mb-3 text-sm text-muted-foreground">
                {a.rules.map((rule) => (
                  <li key={rule.id}>
                    <code>{rule.id}</code>
                    {rule.reason ? `: ${rule.reason}` : ""}
                  </li>
                ))}
              </ul>
              <ApprovalDecision store={store.id} id={a.id} />
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
