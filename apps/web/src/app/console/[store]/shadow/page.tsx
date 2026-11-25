import Link from "next/link";
import { notFound } from "next/navigation";

import { RoleNeeded, StoreNav } from "@/components/console/store-nav";
import { type Me, type ShadowReport, consoleApi, formatTime } from "@/lib/console/api";
import { intentLabel } from "@/lib/console/labels";
import { cn } from "@/lib/utils";

// The shadow report (item 5.1), for supervisors and admins: over the last days, how often
// the AI agreed with the staff member in the shadowed conversations they finished, per
// intent (theirs), against the target; the would-be actions the policy would have denied;
// and each disagreement.
const PERIODS = [7, 30];
const PERCENT = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
const COLUMNS = [
  ["all", "Agreed"],
  ["intent", "Intent"],
  ["action", "Action"],
  ["handover", "Hand-over"],
] as const;

export default async function ShadowReportPage({
  params,
  searchParams,
}: {
  params: Promise<{ store: string }>;
  searchParams: Promise<{ days?: string }>;
}) {
  const { store: storeId } = await params;
  const asked = Number((await searchParams).days);
  const days = PERIODS.includes(asked) ? asked : 30;
  const me = await consoleApi<Me>("/me");
  const store = me === "forbidden" ? undefined : me.stores.find((s) => s.id === storeId);
  const report = store
    ? await consoleApi<ShadowReport>(`/stores/${encodeURIComponent(store.id)}/shadow?days=${days}`)
    : "forbidden";
  if (!store || me === "forbidden") {
    notFound();
  }
  if (report === "forbidden") {
    return <RoleNeeded store={store} current="/shadow" role={me.role} />;
  }

  const rate = (value: number | null) => (value === null ? "–" : PERCENT.format(value));
  const conversation = (id: string) => `/console/${store.id}/conversations/${id}`;
  return (
    <>
      <h1 className="mb-4 text-2xl font-semibold">{store.name}</h1>
      <StoreNav store={store.id} current="/shadow" role={me.role} />
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm text-muted-foreground">
          Shadowed conversations finished in the last {days} days. Target: the AI agrees in{" "}
          {PERCENT.format(report.target)} of each intent&apos;s.
        </p>
        <nav className="flex gap-2 text-sm" aria-label="Period">
          {PERIODS.map((period) => (
            <Link
              key={period}
              href={`/console/${store.id}/shadow?days=${period}`}
              aria-current={period === days ? "page" : undefined}
              className={cn(
                "rounded border px-2 py-1",
                period === days ? "bg-primary text-primary-foreground" : "bg-white hover:bg-accent",
              )}
            >
              {period} days
            </Link>
          ))}
        </nav>
      </div>

      <section className="mb-6 overflow-x-auto rounded-lg border bg-white p-4">
        <h2 className="mb-3 font-semibold">Agreement by intent</h2>
        {report.total.conversations === 0 ? (
          <p className="text-sm text-muted-foreground">No shadowed conversations finished yet.</p>
        ) : (
          <table className="w-full text-sm" data-slot="agreement">
            <thead>
              <tr className="text-left text-muted-foreground">
                <th className="py-1 pr-4 font-normal">Intent (the team&apos;s)</th>
                <th className="py-1 pr-4 text-right font-normal">Conversations</th>
                {COLUMNS.map(([key, name]) => (
                  <th key={key} className="py-1 pr-4 text-right font-normal">
                    {name}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {[...report.intents, report.total].map((row) => (
                <tr
                  key={row.intent ?? "total"}
                  className={cn(row.intent === null && "border-t font-medium")}
                >
                  <td className="py-1 pr-4">{row.intent ? intentLabel(row.intent) : "All"}</td>
                  <td className="py-1 pr-4 text-right tabular-nums">{row.conversations}</td>
                  {COLUMNS.map(([key]) => {
                    const value = row.rates[key];
                    const short = key === "all" && value !== null && value < report.target;
                    return (
                      <td
                        key={key}
                        className={cn(
                          "py-1 pr-4 text-right tabular-nums",
                          short && "text-destructive",
                        )}
                      >
                        {rate(value)}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section className="mb-6 rounded-lg border bg-white p-4" data-slot="denied">
        <h2 className="mb-1 font-semibold">Would-be actions the policy would have denied</h2>
        <p className="mb-3 text-sm text-muted-foreground">
          {report.denied} in the period (the target is none).
        </p>
        {report.denied_actions.length > 0 && (
          <ul className="space-y-1 text-sm">
            {report.denied_actions.map((a, i) => (
              <li key={i}>
                <Link href={conversation(a.conversation_id)} className="underline">
                  {a.action}
                </Link>{" "}
                <span className="text-muted-foreground">
                  · {a.rules.join(", ") || "no rule"} · {formatTime(a.at)}
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="rounded-lg border bg-white p-4" data-slot="disagreements">
        <h2 className="mb-3 font-semibold">Disagreements</h2>
        {report.disagreements.length === 0 ? (
          <p className="text-sm text-muted-foreground">None.</p>
        ) : (
          <ul className="space-y-3 text-sm">
            {report.disagreements.map((d) => (
              <li key={d.conversation_id}>
                <Link href={conversation(d.conversation_id)} className="font-medium underline">
                  {intentLabel(d.intent)}, finished by {d.finished_by}
                </Link>{" "}
                <span className="text-muted-foreground">· {formatTime(d.finished_at)}</span>
                <ul className="mt-1 ml-4 list-disc">
                  {!d.agreed.intent && (
                    <li>
                      Intent: the team {intentLabel(d.intent)}, the AI{" "}
                      {d.ai_intent ? intentLabel(d.ai_intent) : "none"}
                    </li>
                  )}
                  {!d.agreed.action && (
                    <li>
                      Action: the team chose &ldquo;{d.action}&rdquo;; the AI chose &ldquo;
                      {d.ai_action}&rdquo;
                    </li>
                  )}
                  {!d.agreed.handover && (
                    <li>
                      Hand-over: the team {d.action === "handed on" ? "handed it on" : "didn't"},
                      the AI {d.ai_handed_over ? "would have" : "wouldn't have"}
                    </li>
                  )}
                </ul>
              </li>
            ))}
          </ul>
        )}
      </section>
    </>
  );
}
