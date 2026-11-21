import Link from "next/link";

import type { Role } from "@/lib/console/api";
import { cn } from "@/lib/utils";

type View = "" | "/escalations" | "/approvals" | "/dashboard" | "/settings";

const VIEWS: { label: string; path: View; roles: Role[] }[] = [
  { label: "Escalations", path: "/escalations", roles: ["agent", "supervisor", "admin"] },
  { label: "All conversations", path: "", roles: ["agent", "supervisor", "admin"] },
  { label: "Approvals", path: "/approvals", roles: ["supervisor", "admin"] },
  { label: "Dashboard", path: "/dashboard", roles: ["supervisor", "admin"] },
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
