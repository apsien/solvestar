import Link from "next/link";

import type { Role, Store } from "@/lib/console/api";
import { cn } from "@/lib/utils";

type View = "" | "/escalations" | "/approvals" | "/dashboard" | "/shadow" | "/settings";

const VIEWS: { label: string; path: View; roles: Role[] }[] = [
  { label: "Escalations", path: "/escalations", roles: ["agent", "supervisor", "admin"] },
  { label: "All conversations", path: "", roles: ["agent", "supervisor", "admin"] },
  { label: "Approvals", path: "/approvals", roles: ["supervisor", "admin"] },
  { label: "Dashboard", path: "/dashboard", roles: ["supervisor", "admin"] },
  { label: "Shadow report", path: "/shadow", roles: ["supervisor", "admin"] },
  { label: "Settings", path: "/settings", roles: ["admin"] },
];

export function StoreNav({ store, current, role }: { store: string; current: View; role: Role }) {
  return (
    <nav className="mb-4 flex gap-4 border-b text-sm" aria-label="Store views">
      {VIEWS.filter((view) => view.roles.includes(role)).map((view) => (
        <Link
          key={view.label}
          href={`/console/${store}${view.path}`}
          aria-current={view.path === current ? "page" : undefined}
          className={cn(
            "-mb-px border-b-2 px-1 pb-2",
            view.path === current
              ? "border-primary font-medium"
              : "border-transparent text-muted-foreground hover:text-foreground",
          )}
        >
          {view.label}
        </Link>
      ))}
    </nav>
  );
}

// A view of a store the user is in but their role doesn't include: said plainly, with the
// views they have. A store they aren't in stays a 404.
export function RoleNeeded({
  store,
  current,
  role,
}: {
  store: Store;
  current: View;
  role: Role;
}) {
  const view = VIEWS.find((v) => v.path === current)!;
  const roles = view.roles.map((r) => `${r}s`).join(" and ");
  return (
    <>
      <h1 className="mb-4 text-2xl font-semibold">{store.name}</h1>
      <StoreNav store={store.id} current={current} role={role} />
      <p role="alert" data-slot="role-needed" className="text-muted-foreground">
        {view.label} is only for {roles}. You&apos;re signed in as {article(role)} {role}.
      </p>
    </>
  );
}

function article(word: string) {
  return /^[aeiou]/.test(word) ? "an" : "a";
}
