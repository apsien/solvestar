import Link from "next/link";
import { notFound } from "next/navigation";

import { BarChart } from "@/components/console/bar-chart";
import { RoleNeeded, StoreNav } from "@/components/console/store-nav";
import { type Dashboard, type EscalationReason, type Me, consoleApi } from "@/lib/console/api";
import { cn } from "@/lib/utils";

// The store's business dashboard (Project Plan §6.3), for supervisors and admins: volume,
// the automated resolution rate, escalations, and the model cost, over its last days (UTC).
const PERIODS = [7, 30, 90];
const REASONS: Record<EscalationReason, string> = {
  customer_asked: "The customer asked for a person",
  abusive: "Abusive messages",
  high_risk: "High risk, unhappy customer",
  model: "The AI handed over",
  system: "A rule, a limit, or a failure",
};
const PERCENT = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
const USD = new Intl.NumberFormat("en", { style: "currency", currency: "USD" });
const DAY = new Intl.DateTimeFormat("en", { month: "short", day: "numeric", timeZone: "UTC" });

export default async function DashboardPage({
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
  const result = store
    ? await consoleApi<Dashboard>(`/stores/${encodeURIComponent(store.id)}/dashboard?days=${days}`)
    : "forbidden";
  if (!store || me === "forbidden") {
    notFound();
  }
  if (result === "forbidden") {
    return <RoleNeeded store={store} current="/dashboard" role={me.role} />;
  }

  const { totals, daily } = result;
  const day = (date: string) => DAY.format(new Date(`${date}T00:00:00Z`));
  return (
    <>
      <h1 className="mb-4 text-2xl font-semibold">{store.name}</h1>
      <StoreNav store={store.id} current="/dashboard" role={me.role} />
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm text-muted-foreground">
          {day(result.from)} to {day(result.to)} (UTC)
        </p>
        <nav className="flex gap-2 text-sm" aria-label="Period">
          {PERIODS.map((period) => (
            <Link
              key={period}
              href={`/console/${store.id}/dashboard?days=${period}`}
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

      <dl className="mb-6 grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
        <Stat label="Conversations" slot="conversations" value={String(totals.conversations)} />
        <Stat
          label="Automated resolution"
          slot="automated"
          value={
            totals.automated_resolution_rate === null
              ? "–"
              : PERCENT.format(totals.automated_resolution_rate)
          }
          note={`${totals.automated} of ${totals.outcomes} with an outcome`}
        />
        <Stat
          label="Escalations"
          slot="escalations"
          value={String(totals.escalations)}
          note={`${totals.resolved_by_ai} resolved by the AI, ${totals.resolved_by_team} by the team`}
        />
        <Stat label="Model cost" slot="cost" value={USD.format(Number(totals.model_cost_usd))} />
        <Stat
          label="Cost per resolution"
          slot="cost-per-resolution"
          value={
            totals.cost_per_resolution_usd === null
              ? "–"
              : USD.format(Number(totals.cost_per_resolution_usd))
          }
          note="model calls only"
        />
      </dl>

      <div className="mb-6 grid gap-4 lg:grid-cols-3">
        <BarChart
          title="Conversations per day"
          series={[{ name: "Conversations", className: "fill-primary" }]}
          bars={daily.map((d) => ({ label: day(d.date), values: [d.conversations] }))}
        />
        <BarChart
          title="Outcomes per day"
          series={[
            { name: "Resolved by the AI", className: "fill-primary" },
            { name: "Resolved by the team", className: "fill-muted-foreground" },
            { name: "Escalated", className: "fill-destructive" },
          ]}
          bars={daily.map((d) => ({
            label: day(d.date),
            values: [d.resolved_by_ai, d.resolved_by_team, d.escalations],
          }))}
        />
        <BarChart
          title="Model cost per day"
          series={[{ name: "Cost", className: "fill-primary" }]}
          bars={daily.map((d) => ({ label: day(d.date), values: [Number(d.model_cost_usd)] }))}
          format={(value) => USD.format(value)}
        />
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Breakdown title="By intent" slot="by-intent" counts={totals.by_intent} />
        <Breakdown title="By channel" slot="by-channel" counts={totals.by_channel} />
        <Breakdown
          title="Escalations by reason"
          slot="by-reason"
          counts={Object.fromEntries(
            Object.entries(totals.escalations_by_reason).map(([reason, n]) => [
              REASONS[reason as EscalationReason] ?? reason,
              n,
            ]),
          )}
        />
      </div>
      <p className="mt-4 text-xs text-muted-foreground">
        Automated resolution: of the conversations started in the period that were resolved or
        handed to a person, those the AI resolved without a person and that weren&apos;t reopened.
        Satisfaction (CSAT) isn&apos;t collected yet.
      </p>
    </>
  );
}

function Stat({
  label,
  slot,
  value,
  note,
}: {
  label: string;
  slot: string;
  value: string;
  note?: string;
}) {
  return (
    <div className="rounded-lg border bg-white p-4" data-slot={slot}>
      <dt className="text-sm text-muted-foreground">{label}</dt>
      <dd className="text-2xl font-semibold">{value}</dd>
      {note && <dd className="text-xs text-muted-foreground">{note}</dd>}
    </div>
  );
}

function Breakdown({
  title,
  slot,
  counts,
}: {
  title: string;
  slot: string;
  counts: Record<string, number>;
}) {
  const rows = Object.entries(counts);
  const max = Math.max(1, ...rows.map(([, n]) => n));
  return (
    <section className="rounded-lg border bg-white p-4" data-slot={slot}>
      <h2 className="mb-3 font-semibold">{title}</h2>
      {rows.length === 0 ? (
        <p className="text-sm text-muted-foreground">None yet.</p>
      ) : (
        <table className="w-full text-sm">
          <tbody>
            {rows.map(([name, n]) => (
              <tr key={name}>
                <td className="py-1 pr-2">{name}</td>
                <td className="w-1/2 py-1">
                  <div className="h-2 rounded bg-primary" style={{ width: `${(n / max) * 100}%` }} />
                </td>
                <td className="py-1 pl-2 text-right tabular-nums">{n}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
