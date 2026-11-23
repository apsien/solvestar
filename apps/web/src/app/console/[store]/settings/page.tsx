import { notFound } from "next/navigation";

import { RoleNeeded, StoreNav } from "@/components/console/store-nav";
import { PolicyEditor, ThemeForm } from "@/components/console/store-settings";
import { type Me, type PolicySource, type Theme, consoleApi, formatTime } from "@/lib/console/api";

export default async function Settings({ params }: { params: Promise<{ store: string }> }) {
  const { store: storeId } = await params;
  const me = await consoleApi<Me>("/me");
  const store = me === "forbidden" ? undefined : me.stores.find((s) => s.id === storeId);
  const path = store ? `/stores/${encodeURIComponent(store.id)}` : "";
  const theme = store ? await consoleApi<Theme>(`${path}/theme`) : "forbidden";
  const policy = store ? await consoleApi<PolicySource>(`${path}/policy`) : "forbidden";
  if (!store || me === "forbidden") {
    notFound();
  }
  if (theme === "forbidden" || policy === "forbidden") {
    return <RoleNeeded store={store} current="/settings" role={me.role} />;
  }

  return (
    <>
      <h1 className="mb-4 text-2xl font-semibold">{store.name}</h1>
      <StoreNav store={store.id} current="/settings" role={me.role} />
      <div className="grid gap-8 lg:grid-cols-[1fr_2fr]">
        <section aria-labelledby="theme" className="rounded-lg border bg-white p-4">
          <h2 id="theme" className="mb-3 font-semibold">
            Chat widget
          </h2>
          <ThemeForm store={store.id} theme={theme} />
        </section>
        <section aria-labelledby="policy" className="rounded-lg border bg-white p-4">
          <h2 id="policy" className="mb-1 font-semibold">
            Policy for the agent&apos;s actions
          </h2>
          <p className="mb-3 text-sm text-muted-foreground" data-slot="policy-version">
            Version {policy.version},{" "}
            {policy.saved_by
              ? `saved by ${policy.saved_by} on ${formatTime(policy.saved_at!)}`
              : "from the store's policy file"}
            . The agent uses a saved version from its next message.
          </p>
          {/* A saved version replaces the editor, with the new version to save from. */}
          <PolicyEditor key={policy.version} store={store.id} policy={policy} />
          {policy.history.length > 0 && (
            <details className="mt-4 text-sm">
              <summary className="cursor-pointer">Saved versions</summary>
              <ul className="mt-2 space-y-1 text-muted-foreground">
                {policy.history.map((v) => (
                  <li key={v.version}>
                    Version {v.version}: {v.saved_by}, {formatTime(v.saved_at)}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </section>
      </div>
    </>
  );
}
